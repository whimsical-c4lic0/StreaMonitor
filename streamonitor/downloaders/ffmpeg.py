import errno
import glob
import os
import subprocess
import threading
import time
from threading import Thread

import requests.cookies

from parameters import (
    CONTAINER,
    DEBUG,
    FFMPEG_PATH,
    FFMPEG_READRATE,
    FFMPEG_REMUX_TIMEOUT,
    FFMPEG_STALL_TIMEOUT,
    SEGMENT_TIME,
)
from streamonitor.downloaders.process import child_process_options
from streamonitor.downloaders.recording import remux


def _buildInputArgs(url):
    if isinstance(url, os.PathLike):
        local_playlist = os.fspath(url)
        return (
            ['-protocol_whitelist', 'file,http,https,tcp,tls,crypto,data', '-i', local_playlist],
            local_playlist,
        )
    return ['-i', url], None


def _stopProcess(process, stop_lock, timeout=10):
    """Ask ffmpeg to quit, then kill it if it does not exit in time."""
    with stop_lock:
        if process.poll() is not None:
            return
        try:
            process.communicate(b'q', timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
        except (ValueError, OSError):
            pass


def getVideoFfmpeg(self, url, filename):
    is_local_playlist = isinstance(url, os.PathLike)
    cmd = [FFMPEG_PATH, '-n', '-fflags', '+discardcorrupt+genpts']

    # HTTP protocol options are rejected by ffmpeg when the input is a local
    # playlist. Chaturbate's chunklists only need the session token embedded in
    # their URLs, so they work without the cookie and user-agent options.
    if not is_local_playlist:
        cmd.extend(['-user_agent', self.headers['User-Agent']])

        if type(self.cookies) is requests.cookies.RequestsCookieJar:
            cookies_text = ''
            for cookie in self.cookies:
                cookies_text += (
                    cookie.name + "=" + cookie.value + "; path=" + cookie.path + '; domain=' + cookie.domain + '\n'
                )
            if len(cookies_text) > 10:
                cookies_text = cookies_text[:-1]
            cmd.extend(['-cookies', cookies_text])

    if FFMPEG_READRATE:
        cmd.extend(['-readrate', f'{FFMPEG_READRATE!s}'])

    # These are HLS demuxer options. FFmpeg refuses to start when they are
    # passed for a non-HLS input (e.g. AmateurTV's progressive fMP4 stream).
    if is_local_playlist or '.m3u8' in str(url).lower():
        cmd.extend(
            [
                '-max_reload',
                '20',
                '-seg_max_retry',
                '20',
                '-m3u8_hold_counters',
                '20',
            ]
        )

    # CMAF master playlists are written to a local temporary file so ffmpeg can
    # align the separate audio and video renditions by program date time.
    input_args, local_playlist = _buildInputArgs(url)
    cmd.extend(input_args)
    cmd.extend(['-c:a', 'copy', '-c:v', 'copy'])

    output_path = None
    segment_glob = None
    if SEGMENT_TIME is not None:
        stem = os.path.splitext(filename)[0]
        # Segment mode writes files ffmpeg names itself.  Track their aggregate
        # size so the stall watchdog still works when there is no single
        # output_path.  The recording folder can contain glob metacharacters
        # (for example "name [site]"), so escape the pattern.
        extension = 'capture.mp4' if CONTAINER == 'mp4' else CONTAINER
        segment_glob = glob.escape(stem) + '_*.' + extension
        cmd.extend(
            [
                '-f',
                'segment',
                '-reset_timestamps',
                '1',
                '-segment_time',
                str(SEGMENT_TIME),
                *(['-segment_format_options', 'movflags=+frag_keyframe'] if CONTAINER == 'mp4' else []),
                f'{stem}_%05d.{extension}',
            ]
        )
    else:
        output_path = filename
        # A recording can be interrupted and resumed, so every output file has
        # to stay readable on its own. Fragmented mp4 keeps the index in front
        # of every fragment, unlike a regular mp4 that is unplayable when
        # ffmpeg is killed before it writes the index.
        #
        # Do not add +empty_moov here: it makes ffmpeg disable automatic
        # bitstream filtering, so ADTS AAC streams (Cam4 and other MPEG-TS
        # HLS sources) cannot be muxed into mp4. +frag_keyframe alone keeps
        # interrupted recordings playable and leaves the automatic
        # aac_adtstoasc filter enabled.
        if CONTAINER == 'mp4':
            output_path = os.path.splitext(filename)[0] + '.capture.mp4'
            cmd.extend(['-movflags', '+frag_keyframe'])
        cmd.extend([output_path])

    class _Stopper:
        def __init__(self):
            self.stop = False

        def pls_stop(self):
            self.stop = True

    stopping = _Stopper()
    stop_lock = threading.Lock()
    error = False
    stalled = False

    def segmentFiles():
        if not segment_glob:
            return []
        files = []
        for path in glob.glob(segment_glob):
            try:
                files.append((path, os.path.getsize(path)))
            except OSError:
                pass
        return files

    def outputSize():
        """Current size of the recording, used to detect a stalled ffmpeg."""
        if output_path is not None:
            try:
                return os.path.getsize(output_path)
            except OSError:
                return 0
        return sum(size for _, size in segmentFiles())

    def watch(process):
        nonlocal stalled
        last_size = outputSize()
        last_change = time.monotonic()
        # A stream that never starts is only stopped after a longer grace
        # period, so slow connections are not killed during startup.
        startup_timeout = max(FFMPEG_STALL_TIMEOUT * 3, 120)
        while process.poll() is None:
            time.sleep(2)
            if process.poll() is not None:
                return
            size = outputSize()
            if size != last_size:
                last_size = size
                last_change = time.monotonic()
                continue
            timeout = FFMPEG_STALL_TIMEOUT if last_size > 0 else startup_timeout
            if time.monotonic() - last_change >= timeout:
                stalled = True
                self.logger.error(f'No output for {timeout}s, stopping the stalled recording')
                _stopProcess(process, stop_lock)
                return

    def execute():
        nonlocal error
        log = None
        try:
            if DEBUG:
                log = open(filename + '.stderr.log', 'w+')
            process = subprocess.Popen(
                args=cmd,
                stdin=subprocess.PIPE,
                stderr=log or subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                **child_process_options(),
            )
        except OSError as e:
            if e.errno == errno.ENOENT:
                self.logger.error('FFMpeg executable not found!')
                error = True
                return
            else:
                self.logger.error("Got OSError, errno: " + str(e.errno))
                error = True
                return
        finally:
            if log:
                log.close()

        # Single-file output uses its size; segmented output uses the
        # aggregate size of the files ffmpeg creates.
        if FFMPEG_STALL_TIMEOUT and (output_path is not None or segment_glob):
            Thread(target=watch, args=(process,), daemon=True).start()

        while process.poll() is None:
            if stopping.stop:
                _stopProcess(process, stop_lock)
                break
            try:
                process.wait(1)
            except subprocess.TimeoutExpired:
                pass

        if stalled:
            error = True
            return

        if process.returncode not in (0, 255):
            self.logger.error('The process exited with an error. Return code: ' + str(process.returncode))
            error = True
            return

    try:
        self.stopDownload = stopping.pls_stop
        if (output_path and os.path.exists(output_path)) or (segment_glob and segmentFiles()):
            self.logger.error('Recording destination already exists; refusing to overwrite it')
            return False
        if getattr(self, 'running', True):
            execute()
        else:
            return False
    finally:
        self.stopDownload = None
        if local_playlist:
            try:
                os.unlink(local_playlist)
            except OSError:
                pass
    if output_path is not None:
        if not os.path.isfile(output_path):
            return False
        if not os.path.getsize(output_path):
            os.unlink(output_path)
            return False
        if output_path != filename:
            saved = remux(
                output_path, filename, ffmpeg=FFMPEG_PATH, timeout=FFMPEG_REMUX_TIMEOUT, logger=self.logger, debug=DEBUG
            )
            return saved and not error
    else:
        segments = segmentFiles()
        if not segments:
            return False
        for path, size in segments:
            if not size:
                os.unlink(path)
                error = True
            elif CONTAINER == 'mp4':
                target = path.removesuffix('.capture.mp4') + '.mp4'
                if not remux(
                    path, target, ffmpeg=FFMPEG_PATH, timeout=FFMPEG_REMUX_TIMEOUT, logger=self.logger, debug=DEBUG
                ):
                    error = True
    return not error
