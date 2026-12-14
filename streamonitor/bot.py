from __future__ import unicode_literals

import os
import re
import subprocess
import tempfile
import time
import traceback
from datetime import datetime
from enum import Enum
from pathlib import Path
from threading import Thread
from time import sleep
from urllib.parse import urljoin

import m3u8
from curl_cffi import requests

import streamonitor.log as log
from parameters import (
    CONTAINER,
    DEBUG,
    DOWNLOADS_DIR,
    FFMPEG_PATH,
    FFMPEG_PROBE_TIMEOUT,
    FFMPEG_REMUX_TIMEOUT,
    HTTP_USER_AGENT,
    SEGMENT_TIME,
    WANTED_RESOLUTION,
    WANTED_RESOLUTION_PREFERENCE,
)
from streamonitor.downloaders.ffmpeg import getVideoFfmpeg
from streamonitor.downloaders.process import format_failure, run_bounded
from streamonitor.downloaders.publication import publish, recording_lock, resume_publications, staging
from streamonitor.downloaders.recording import decodes, probe_media, remux
from streamonitor.enums import COUNTRIES, GENDER_DATA, Gender, Status
from streamonitor.models import VideoData

LOADED_SITES: "set[type[Bot]]" = set()


class Bot(Thread):
    site: str | None = None
    siteslug: str | None = None
    aliases: list[str] = []
    ratelimit = False
    bulk_update = False

    sleep_on_private = 5
    sleep_on_offline = 5
    sleep_on_long_offline = 300
    sleep_on_error = 20
    sleep_on_ratelimit = 180
    long_offline_timeout = 600

    headers = {"User-Agent": HTTP_USER_AGENT}

    html_headers = {
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Encoding': 'none',
        'Accept-Language': 'en,en-US;q=0.9,en-US;q=0.8,en;q=0.7',
        'Pragma': 'no-cache',
        'Priority': 'u=4',
        'Sec-Fetch-Dest': 'document',
        'Sec-Fetch-Mode': 'navigate',
        'Sec-Fetch-Site': 'cross-site',
        'Sec-Fetch-User': '?1',
        'Upgrade-Insecure-Requests': '1',
    }

    status_messages = {
        Status.UNKNOWN: "Unknown error",
        Status.PUBLIC: "Channel online",
        Status.OFFLINE: "No stream",
        Status.LONG_OFFLINE: "No stream for a while",
        Status.PRIVATE: "Private show",
        Status.RATELIMIT: "Rate limited",
        Status.NOTEXIST: "Nonexistent user",
        Status.NOTRUNNING: "Not running",
        Status.ERROR: "Error on downloading",
        Status.RESTRICTED: "Model is restricted, maybe geo-block",
    }

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)

        if cls.site:
            global LOADED_SITES
            LOADED_SITES.add(cls)

    def __init__(self, username):
        super().__init__()
        self.username = username
        self.logger = self.getLogger()

        # Impersonate a browser: some sites (e.g. camsoda) reject curl_cffi's default
        # fingerprint with a 403, which would otherwise surface as a false rate limit.
        self.session = requests.Session(impersonate="chrome")
        self.session.headers.update(self.headers)
        self.cookies = None
        self.cookieUpdater = None
        self.cookie_update_interval = 0

        # this will store the latest status of the current model
        self.previous_status = None

        self.lastInfo = {}  # This dict will hold information about stream after getStatus is called. One can use this in getVideoUrl
        self.running = False
        self.quitting = False
        self.sc: Status = Status.NOTRUNNING  # Status code
        self.getVideo = getVideoFfmpeg
        self.stopDownload = None
        self.recording = False
        self.video_files = []
        self.video_files_total_size = 0
        # A streamer that stays online is one logical recording. When an
        # attempt is interrupted (network error, stalled ffmpeg, expired stream
        # URL) the next attempt continues in a part file. All parts are merged
        # into recording_base once the show is over.
        self.recording_base = None
        self.recording_parts = []
        self._recoveredRecordings = False
        self.cache_file_list()

        self.gender = None
        self.country = None
        self.url = self.getWebsiteURL()

    def setUsername(self, username):
        self.username = username
        self.logger = self.getLogger()
        self.cache_file_list()
        self.url = self.getWebsiteURL()

    def getLogger(self):
        if hasattr(self, 'logger') and self.logger:
            self.logger.removeHandler(self.logger.handlers[0])
        return log.Logger("[" + self.siteslug + "] " + self.username).get_logger()

    def restart(self):
        self.running = True

    def stop(self, a, b, thread_too=False):
        if self.running:
            self.log("Stopping...")
            self.running = False
            stop = self.stopDownload
            if stop:
                stop()
        if thread_too:
            self.quitting = True

    def getStatus(self):
        return Status.UNKNOWN

    def log(self, message):
        self.logger.info(message)

    def debug(self, message, filename=None):
        if DEBUG:
            self.logger.debug(message)
            if not filename:
                filename = os.path.join(self.outputFolder, 'debug.log')
            with open(filename, 'a+') as debugfile:
                debugfile.write(message + '\n')

    def status(self):
        message = self.status_messages.get(self.sc) or self.status_messages.get(Status.UNKNOWN)
        if self.sc == Status.NOTEXIST:
            self.running = False
        return message

    def getWebsiteURL(self):
        return "javascript:void(0)"

    @property
    def country_data(self):
        return COUNTRIES.get(self.country, {'flag': '', 'name': 'Unknown'})

    @property
    def gender_data(self):
        return GENDER_DATA.get(self.gender, GENDER_DATA.get(Gender.UNKNOWN))

    @property
    def last_stream(self):
        """Unix timestamp of the most recent recording, or 0 if none.

        Derived from recording file mtimes; a currently-recording streamer's
        growing file keeps this near 'now', so it sorts as most recent.
        """
        files = getattr(self, 'video_files', None)
        if not files:
            return 0
        return max((getattr(v, 'mtime', 0) for v in files), default=0)

    def cache_file_list(self):
        videos_folder = self.outputFolder
        _videos = []
        _total_size = 0
        if os.path.isdir(videos_folder):
            try:
                for file in os.scandir(videos_folder):
                    if file.is_dir() or self._TEMP_PATTERN.search(file.name) or '.merged.' in file.name:
                        continue
                    if os.path.splitext(file.name)[1][1:] not in ['mp4', 'mkv', 'webm', 'mov', 'avi', 'wmv']:
                        continue
                    video = VideoData(file, self.username)
                    _total_size += video.filesize
                    _videos.append(video)
            except Exception as e:
                self.logger.warning(e)
        self.video_files = _videos
        self.video_files_total_size = _total_size

    def nextRecordingFilename(self):
        """Output file for the next recording attempt.

        Consecutive attempts for the same show write part files so the
        recording can be resumed without creating several separate videos.
        """
        if SEGMENT_TIME is None and self.recording_base and self.recording_parts:
            stem, ext = os.path.splitext(self.recording_base)
            filename = f'{stem}.part{len(self.recording_parts)}{ext}'
            self.recording_parts.append(filename)
            return filename
        stem, ext = os.path.splitext(self.genOutFilename())
        stem += getattr(self, 'filename_extra_suffix', '')
        # A fast reconnect or restart can occur within the same timestamp.
        folder, name = os.path.split(stem)
        if folder and os.path.isdir(folder):
            names = os.listdir(folder)
            candidate = name
            index = 1
            while any(item.startswith((candidate + '.', candidate + '_')) for item in names):
                candidate = f'{name}-{index}'
                index += 1
            stem = os.path.join(folder, candidate)
        if SEGMENT_TIME is not None:
            return stem + ext
        self.recording_base = stem + ext
        self.recording_parts = [self.recording_base]
        return self.recording_base

    def hasRecordingInProgress(self):
        return bool(self.recording_base and self.recording_parts)

    def _isReadablePart(self, path):
        """Check that ffmpeg can open a recording part.

        A part that was killed before ffmpeg could write its index is not
        playable and would make the merge stop early.
        """
        try:
            result = run_bounded(
                [FFMPEG_PATH, '-v', 'error', '-xerror', '-i', path, '-t', '0', '-f', 'null', '-'],
                timeout=FFMPEG_PROBE_TIMEOUT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
        except OSError as e:
            self.logger.warning(e)
            return False
        if result.timed_out:
            self.logger.warning(
                f'Timed out probing {os.path.basename(path)} after {FFMPEG_PROBE_TIMEOUT}s; '
                'keeping it as a separate file'
            )
            return False
        return result.returncode == 0

    def finalizeRecording(self):
        """Merge the parts of the current show into a single video file."""
        self._hls_history = None
        base = self.recording_base
        parts = self.recording_parts
        self.recording_base = None
        self.recording_parts = []
        if not base or not parts:
            return
        self._consolidateParts(base, parts)

    def _consolidateParts(self, base, parts):
        """Drop empty parts and merge the rest into ``base``.

        Shared by the normal end-of-show merge and the recovery of parts a
        killed process left behind.
        """
        existing = []
        for part in parts:
            # A failed remux may have left a missing part in the middle.
            # Preserve the order until startup recovery can fill that gap.
            stem = os.path.splitext(part)[0]
            if any(os.path.exists(stem + suffix) for suffix in self._TEMP_SUFFIXES):
                return
            try:
                if os.path.getsize(part) > 0:
                    existing.append(part)
                    continue
            except FileNotFoundError:
                continue
            except OSError as exc:
                self.logger.warning(exc)
                return
            # Attempts that never wrote media (e.g. a refused stream URL)
            # leave empty files behind.
            try:
                os.unlink(part)
            except OSError:
                pass

        if not existing:
            return

        if len(existing) == 1:
            # A single attempt produced media, no merge needed. It may still be
            # stored as a part file if an earlier attempt failed.
            if existing[0] != base and self._isReadablePart(existing[0]):
                try:
                    with staging(Path(base).parent) as folder:
                        staged = folder / Path(base).name
                        os.link(existing[0], staged)
                        publish(folder, [staged], [Path(existing[0])])
                except OSError as e:
                    self.logger.warning(e)
            return

        usable = []
        for part in existing:
            if self._isReadablePart(part):
                usable.append(part)
            else:
                self.logger.warning(
                    f'Recording part {os.path.basename(part)} is damaged, keeping it as a separate file'
                )

        if len(usable) != len(existing):
            return

        profiles = []
        for part in usable:
            profile = probe_media(part, FFMPEG_PATH)
            if profile is None or (profiles and profile[0] != profiles[0][0]):
                self.logger.warning('Recording parts have incompatible or unreadable streams; keeping them separate')
                return
            profiles.append(profile)
        expected = [sum(counts) if all(counts) else 0 for counts in zip(*(p[1] for p in profiles))]
        total_size = sum(os.path.getsize(part) for part in usable)
        stem, ext = os.path.splitext(base)
        list_path = stem + '.concat.txt'
        merged_path = stem + '.merged' + ext
        try:
            with open(list_path, 'w', encoding='utf-8') as list_file:
                for part in usable:
                    path = os.path.abspath(part).replace("'", "'\\''")
                    list_file.write(f"file '{path}'\n")

            self.log(f'Merging {len(usable)} recording parts into one file')
            result = run_bounded(
                [
                    FFMPEG_PATH,
                    '-hide_banner',
                    '-loglevel',
                    'error',
                    # Allow FFmpeg to normalize overlapping AAC priming
                    # timestamps at joins. Check errors and frame counts below.
                    '-f',
                    'concat',
                    '-safe',
                    '0',
                    '-i',
                    list_path,
                    '-map',
                    '0:v:0',
                    '-map',
                    '0:a:0?',
                    '-c',
                    'copy',
                    *(['-movflags', '+faststart'] if ext == '.mp4' else []),
                    '-y',
                    merged_path,
                ],
                timeout=FFMPEG_REMUX_TIMEOUT,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
            )
            merged_size = os.path.getsize(merged_path) if os.path.exists(merged_path) else 0
            # The concat demuxer reports success even when it stops at a part
            # it cannot read, so a much smaller result means a partial merge.
            merged = probe_media(merged_path, FFMPEG_PATH) if result.ok and merged_size else None
            if (
                merged
                and not result.stderr
                and merged_size >= total_size * 0.85
                and len(merged[1]) == len(expected)
                and all(not count or actual == count for actual, count in zip(merged[1], expected))
                and decodes(merged_path, FFMPEG_PATH, FFMPEG_REMUX_TIMEOUT, self.logger)
            ):
                with staging(Path(base).parent) as folder:
                    staged = folder / Path(base).name
                    os.replace(merged_path, staged)
                    publish(folder, [staged], [Path(p) for p in usable], replace=Path(base))
            else:
                self.logger.error('Could not merge recording parts, keeping them separate: ' + format_failure(result))
        except Exception as e:
            self.logger.exception(e)
        finally:
            for path in (list_path, merged_path):
                if os.path.exists(path):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass

    # Recording file naming used by the downloaders, plus the part suffix
    # applied by nextRecordingFilename().
    _PART_PATTERN = re.compile(r'^(?P<stem>.+)\.part(?P<number>\d+)(?P<ext>\.[^.]+)$')
    _TEMP_SUFFIXES = ('.tmp.ts', '.tmp.mp4', '.capture.mp4', '.agora.mp4', '.easystream.mp4')
    _TEMP_PATTERN = re.compile(r'\.(?:tmp\.ts|(?:tmp|capture|(?:agora|easystream)(?:-\d+)?)\.mp4)$')

    def _orphanedPartGroups(self, folder):
        """Group leftover ``<show>.partN.<ext>`` files by their target file.

        Returns ``{base_path: [part_paths]}`` with the base recording first
        (when it exists) and the parts in ascending part number.
        """
        groups = {}
        pending = set()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            return groups
        for entry in entries:
            temp = self._TEMP_PATTERN.search(entry.name)
            if temp:
                pending.add(re.sub(r'\.part\d+$', '', entry.name[: temp.start()]))
                continue
            match = self._PART_PATTERN.match(entry.name)
            if not match or not entry.is_file():
                continue
            base = os.path.join(folder, match.group('stem') + match.group('ext'))
            groups.setdefault(base, []).append((int(match.group('number')), entry.path))
        result = {}
        for base, numbered in groups.items():
            if os.path.splitext(os.path.basename(base))[0] in pending:
                continue
            parts = []
            if os.path.isfile(base):
                parts.append(base)
            parts.extend(path for _, path in sorted(numbered))
            result[base] = parts
        return result

    def _hasSegmentFiles(self, path):
        """True when ffmpeg already wrote ``<stem>_NNN.<ext>`` segments."""
        folder, name = os.path.split(path)
        stem = os.path.splitext(name)[0] + '_'
        ext = os.path.splitext(name)[1]
        try:
            entries = os.scandir(folder)
        except OSError:
            return False
        with entries as iterator:
            for entry in iterator:
                if (
                    entry.name.startswith(stem)
                    and entry.name.endswith(ext)
                    and entry.name[len(stem) : -len(ext)].isdigit()
                    and entry.is_file()
                ):
                    return True
        return False

    def _recoverTempRecording(self, temp_path):
        match = self._TEMP_PATTERN.search(temp_path)
        if not match:
            return False
        if not os.path.getsize(temp_path):
            os.unlink(temp_path)
            return False
        capture = match.group() == '.capture.mp4'
        target = temp_path[: match.start()] + ('.mp4' if capture else '.' + CONTAINER)
        if self._hasSegmentFiles(target):
            self.logger.warning(f'Segments already exist, retaining {temp_path}')
            return False
        return remux(
            temp_path,
            target,
            ffmpeg=FFMPEG_PATH,
            timeout=FFMPEG_REMUX_TIMEOUT,
            logger=self.logger,
            segment_time=None if capture else SEGMENT_TIME,
            input_options=('-ignore_editlist', '1') if match.group() == '.tmp.mp4' else (),
        )

    def recoverOrphanedRecordings(self):
        """Finish recordings a previous process left behind.

        ``recording_base`` and ``recording_parts`` only live in memory, so a
        crash or container restart strands part files and raw HLS temp files
        in the download folder. Called once when the bot thread starts.
        """
        if getattr(self, '_recoveredRecordings', False):
            return
        folder = self.outputFolder
        if not os.path.isdir(folder):
            return

        resume_publications(folder)
        self._recoveredRecordings = True
        try:
            for entry in list(os.scandir(folder)):
                if not entry.is_file():
                    continue
                if self._TEMP_PATTERN.search(entry.name):
                    try:
                        self._recoverTempRecording(entry.path)
                    except Exception as e:
                        self.logger.exception(e)
                elif os.path.splitext(entry.name)[0].endswith('.merged') or entry.name.endswith('.concat.txt'):
                    # Left over from a merge that was killed. The parts are
                    # still there, so the merge below rebuilds it.
                    try:
                        os.unlink(entry.path)
                    except OSError:
                        pass
        except OSError as e:
            self.logger.warning(e)
            return

        for base, parts in self._orphanedPartGroups(folder).items():
            try:
                self._consolidateParts(base, parts)
            except Exception as e:
                self.logger.exception(e)
        try:
            self.cache_file_list()
        except Exception as e:
            self.logger.exception(e)

    def _sleep(self, time):
        while time > 0:
            sleep(1)
            time -= 1
            if self.quitting or not self.running:
                return

    def run(self):
        while not self.quitting:
            while not self.running and not self.quitting:
                sleep(1)
            if self.quitting:
                break

            folder = self.outputFolder
            try:
                with recording_lock(folder):
                    self._recoveredRecordings = False
                    self._monitor(folder)
            except OSError as exc:
                self.logger.warning(f'Recording folder unavailable, retrying: {exc}')
                self._sleep(2)

    def _monitor(self, folder):
        while self.running and not self.quitting and self.outputFolder == folder:
            try:
                self.recoverOrphanedRecordings()
            except (OSError, ValueError, KeyError, TypeError) as exc:
                # Never re-merge potentially committed parts, but a conflict
                # in an older show must not block new recordings.
                self.logger.error(f'Skipping orphan recovery; could not resume publication: {exc}')

            offline_time = self.long_offline_timeout + 1  # Don't start polling when streamer was offline at start
            while self.running:
                try:
                    self.recording = False
                    if not self.bulk_update or self.sc == Status.NOTRUNNING:
                        try:
                            self.sc = self.getStatus()
                        except Exception as e:
                            self.logger.exception(e)
                            self.sc = Status.ERROR
                    # Check if the status has changed and log the update if it's different from the previous status
                    if self.sc != self.previous_status:
                        self.log(self.status())
                        self.previous_status = self.sc
                    # The show is over when the streamer is no longer online.
                    # Errors while a show is running only interrupt the stream,
                    # so keep the recording open and resume it later.
                    if self.outputFolder != folder:
                        break  # A site renamed the streamer. Reacquire ownership first.
                    if (self.hasRecordingInProgress() or getattr(self, '_hls_history', None)) and self.sc not in (
                        Status.PUBLIC,
                        Status.RESTRICTED,
                        Status.ERROR,
                        Status.RATELIMIT,
                        Status.UNKNOWN,
                    ):
                        try:
                            self.finalizeRecording()
                            self.cache_file_list()
                        except Exception as e:
                            self.logger.exception(e)
                    if self.sc == Status.ERROR:
                        self._sleep(self.sleep_on_error)
                    if self.sc == Status.OFFLINE:
                        offline_time += self.sleep_on_offline
                        if offline_time > self.long_offline_timeout:
                            self.sc = Status.LONG_OFFLINE
                    elif self.sc == Status.PUBLIC or self.sc == Status.PRIVATE:
                        offline_time = 0
                        if self.sc == Status.PUBLIC:
                            if self.cookie_update_interval > 0 and self.cookieUpdater is not None:

                                def update_cookie():
                                    while self.sc == Status.PUBLIC and not self.quitting and self.running:
                                        self._sleep(self.cookie_update_interval)
                                        ret2 = self.cookieUpdater()
                                        if ret2:
                                            self.debug('Updated cookies')
                                        else:
                                            self.logger.warning('Failed to update cookies')

                                cookie_update_process = Thread(target=update_cookie)
                                cookie_update_process.start()

                            try:
                                video_url = self.getVideoUrl()
                            except Exception as e:
                                self.logger.exception(e)
                                self.logger.error('Failed to get video url')
                                video_url = None
                            if video_url is None:
                                self.sc = Status.ERROR
                                self.logger.error(self.status())
                                self._sleep(self.sleep_on_error)
                                continue
                            if not self.running:
                                break
                            self.log('Started downloading show')
                            self.recording = True
                            file = self.nextRecordingFilename()
                            started = time.monotonic()
                            try:
                                ret = self.getVideo(self, video_url, file)
                            except Exception as e:
                                self.logger.exception(e)
                                ret = False
                            if not ret:
                                self.log('Recording ended with error')
                                self.recording = False
                                self.sc = Status.ERROR
                                self.log(self.status())
                                # A working recording that got interrupted is
                                # resumed quickly; a stream that fails right
                                # away keeps the full error delay.
                                if time.monotonic() - started >= 60:
                                    self._sleep(min(self.sleep_on_error, 5))
                                else:
                                    self._sleep(self.sleep_on_error)
                                continue
                            self.recording = False
                            self.log('Recording ended')
                            try:
                                self.cache_file_list()
                            except Exception as e:
                                self.logger.exception(e)
                except Exception as e:
                    self.logger.exception(e)
                    try:
                        self.cache_file_list()
                    except Exception as e:
                        self.logger.exception(e)
                    self.log(self.status())
                    self.recording = False
                    self._sleep(self.sleep_on_error)
                    continue
                finally:
                    playlist = getattr(self, '_local_playlist', None)
                    if playlist is not None:
                        self._local_playlist = None
                        try:
                            playlist.unlink(missing_ok=True)
                        except OSError as exc:
                            self.logger.warning(f'Could not remove temporary playlist: {exc}')

                if self.quitting:
                    break
                elif self.bulk_update:
                    self._sleep(1)
                elif self.ratelimit:
                    self._sleep(self.sleep_on_ratelimit)
                elif offline_time > self.long_offline_timeout:
                    self._sleep(self.sleep_on_long_offline)
                elif self.sc == Status.PRIVATE:
                    self._sleep(self.sleep_on_private)
                else:
                    self._sleep(self.sleep_on_offline)

            self.sc = Status.NOTRUNNING
            self.log("Stopped")
            try:
                self.finalizeRecording()
                self.cache_file_list()
            except Exception as e:
                self.logger.exception(e)

    def setStatus(self, sc):
        if self.sc == Status.LONG_OFFLINE and sc == Status.OFFLINE:
            return
        self.sc = sc

    def getPlaylistVariants(self, url=None, m3u_data=None):
        sources = []

        if isinstance(m3u_data, m3u8.M3U8):
            variant_m3u8 = m3u_data
        elif isinstance(m3u_data, str):
            variant_m3u8 = m3u8.loads(m3u_data)
        elif not m3u_data or url:
            result = self.session.get(url, headers=self.headers, cookies=self.cookies)
            m3u8_doc = result.content.decode("utf-8")
            variant_m3u8 = m3u8.loads(m3u8_doc)
        else:
            return sources

        for playlist in variant_m3u8.playlists:
            stream_info = playlist.stream_info
            resolution = stream_info.resolution if type(stream_info.resolution) is tuple else (0, 0)
            sources.append(
                {
                    'url': playlist.uri,
                    'resolution': resolution,
                    'frame_rate': stream_info.frame_rate,
                    'bandwidth': stream_info.bandwidth,
                }
            )

        if not variant_m3u8.is_variant and len(sources) >= 1:
            self.logger.warn("Not variant playlist, can't select resolution")
            return None
        return sources  # [(url, (width, height)),...]

    def _selectSource(self, sources):
        if not sources:
            self.logger.error("No available sources")
            return None

        for source in sources:
            width, height = source['resolution']
            if width < height:
                source['resolution_diff'] = width - WANTED_RESOLUTION
            else:
                source['resolution_diff'] = height - WANTED_RESOLUTION

        sources.sort(key=lambda a: abs(a['resolution_diff']))
        selected_source = None

        if WANTED_RESOLUTION_PREFERENCE == 'exact':
            if sources[0]['resolution_diff'] == 0:
                selected_source = sources[0]
        elif WANTED_RESOLUTION_PREFERENCE == 'closest' or len(sources) == 1:
            selected_source = sources[0]
        elif WANTED_RESOLUTION_PREFERENCE == 'exact_or_least_higher':
            for source in sources:
                if source['resolution_diff'] >= 0:
                    selected_source = source
                    break
        elif WANTED_RESOLUTION_PREFERENCE == 'exact_or_highest_lower':
            for source in sources:
                if source['resolution_diff'] <= 0:
                    selected_source = source
                    break
        else:
            self.logger.error('Invalid value for WANTED_RESOLUTION_PREFERENCE')
            return None

        if selected_source is None:
            self.logger.error("Couldn't select a resolution")
        return selected_source

    def getWantedResolutionPlaylist(self, url):
        try:
            sources = self.getPlaylistVariants(url)
            if sources is None:
                return None

            selected_source = self._selectSource(sources)
            if selected_source is None:
                return None

            if selected_source['resolution'][1] != 0:
                frame_rate = ''
                if selected_source['frame_rate'] is not None and selected_source['frame_rate'] != 0:
                    frame_rate = f" {selected_source['frame_rate']}fps"
                self.logger.info(
                    f"Selected {selected_source['resolution'][0]}x{selected_source['resolution'][1]}{frame_rate} resolution"
                )
            selected_source_url = selected_source['url']
            return urljoin(url, selected_source_url)
        except BaseException as e:
            self.logger.error("Can't get playlist, got some error: " + str(e))
            traceback.print_tb(e.__traceback__)
            return None

    def getCmafPlaylist(self, url, enabled=True, master_text=None):
        """Rewrite a CMAF/LL-HLS master playlist for a single rendition.

        CMAF masters list their audio renditions separately through
        EXT-X-MEDIA. Passing one of the video-only variant playlists to ffmpeg
        would drop the audio, while passing the untouched master would give up
        resolution selection. This fetches the master, selects a variant the
        same way as getWantedResolutionPlaylist(), and writes a temporary
        master playlist that pairs that variant with its audio rendition.
        """
        if not enabled:
            self.logger.debug("CMAF master playlist rewrite disabled, using master URL")
            return url

        try:
            if master_text is None:
                result = self.session.get(url, headers=self.headers, cookies=self.cookies, timeout=10)
                if result.status_code != 200:
                    self.logger.warning(
                        f"Could not fetch CMAF master playlist (HTTP {result.status_code}), falling back to master URL"
                    )
                    return url
                master_text = result.text

            content = self.selectCmafMaster(url, master_text)
            if content is None:
                return url
            self._local_playlist = self._writeMasterPlaylist(content)
            return self._local_playlist
        except Exception as e:
            self.logger.warning(f"Failed to build local CMAF master playlist ({e}), falling back to master URL")
            return url

    def selectCmafMaster(self, url, master_text):
        """Pair the configured video variant with its audio without writing a file."""
        master = m3u8.loads(master_text)
        if not master.is_variant:
            return None

        audio_media = {}
        for media in master.media:
            if media.type != 'AUDIO' or not media.uri:
                continue
            audio_media[media.group_id] = {
                'group_id': media.group_id,
                'name': media.name,
                'channels': getattr(media, 'channels', None),
                'uri': urljoin(url, media.uri),
            }

        variants = []
        for playlist in master.playlists:
            stream_info = playlist.stream_info
            resolution = stream_info.resolution if type(stream_info.resolution) is tuple else (0, 0)
            variants.append(
                {
                    'url': urljoin(url, playlist.uri),
                    'resolution': resolution,
                    'frame_rate': stream_info.frame_rate,
                    'bandwidth': stream_info.bandwidth,
                    'codecs': getattr(stream_info, 'codecs', None),
                    'audio_group': getattr(stream_info, 'audio', None),
                }
            )

        if not variants:
            self.logger.warning("CMAF master playlist has no variants, falling back to master URL")
            return None

        selected = self._selectSource(variants)
        if selected is None:
            return None

        if selected['resolution'][1] != 0:
            frame_rate = ''
            if selected['frame_rate'] is not None and selected['frame_rate'] != 0:
                frame_rate = f" {selected['frame_rate']}fps"
            self.logger.info(
                f"Selected {selected['resolution'][0]}x{selected['resolution'][1]}{frame_rate} resolution (CMAF)"
            )

        audio_group = selected['audio_group']
        media = audio_media.get(audio_group) if audio_group else None
        if media is None:
            self.logger.warning("No matching audio group in CMAF master playlist, falling back to master URL")
            return None

        return self._buildMasterPlaylist(master, selected, media)

    @staticmethod
    def _buildMasterPlaylist(master, variant, media):
        lines = ['#EXTM3U']

        version = getattr(master, 'version', None)
        if version:
            lines.append(f'#EXT-X-VERSION:{version}')
        lines.append('#EXT-X-INDEPENDENT-SEGMENTS')

        media_attrs = [
            'TYPE=AUDIO',
            f'GROUP-ID="{media["group_id"]}"',
        ]
        if media.get('name'):
            media_attrs.append(f'NAME="{media["name"]}"')
        media_attrs.extend(['DEFAULT=YES', 'AUTOSELECT=YES', 'FORCED=NO'])
        if media.get('channels'):
            media_attrs.append(f'CHANNELS="{media["channels"]}"')
        media_attrs.append(f'URI="{media["uri"]}"')
        lines.append('#EXT-X-MEDIA:' + ','.join(media_attrs))

        stream_attrs = [f'BANDWIDTH={variant["bandwidth"]}']
        width, height = variant['resolution']
        if width and height:
            stream_attrs.append(f'RESOLUTION={width}x{height}')
        frame_rate = variant.get('frame_rate')
        if frame_rate:
            try:
                stream_attrs.append(f'FRAME-RATE={float(frame_rate):.3f}')
            except (TypeError, ValueError):
                stream_attrs.append(f'FRAME-RATE={frame_rate}')
        if variant.get('codecs'):
            stream_attrs.append(f'CODECS="{variant["codecs"]}"')
        stream_attrs.append(f'AUDIO="{variant["audio_group"]}"')
        lines.append('#EXT-X-STREAM-INF:' + ','.join(stream_attrs))
        lines.append(variant['url'])

        return '\n'.join(lines) + '\n'

    @staticmethod
    def _writeMasterPlaylist(content):
        fd, path = tempfile.mkstemp(prefix='streamonitor-cmaf-', suffix='.m3u8')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as playlist_file:
                playlist_file.write(content)
        except BaseException:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        return Path(path)

    def getVideoUrl(self):
        pass

    def progressInfo(self, p):
        if p['status'] == 'downloading':
            self.log("Downloading " + str(round(float(p['downloaded_bytes']) / float(p['total_bytes']) * 100, 1)) + "%")
        if p['status'] == 'finished':
            self.log("Show ended. File:" + p['filename'])

    @property
    def outputFolder(self):
        return str(os.path.join(DOWNLOADS_DIR, self.username + ' [' + self.siteslug + ']'))

    def genOutFilename(self, create_dir=True):
        folder = self.outputFolder
        if create_dir:
            os.makedirs(folder, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        filename = os.path.join(folder, f'{self.username}-{timestamp}.{CONTAINER}')
        return filename

    @classmethod
    def fromConfig(cls, data):
        instance = cls(username=data['username'])
        instance.running = data.get('running', True)
        instance.country = data.get('country')
        instance.gender = data.get('gender')
        return instance

    def export(self):
        return {
            "site": self.site,
            "username": self.username,
            "running": self.running,
            "country": self.country,
            "gender": self.gender.value if isinstance(self.gender, Enum) else self.gender,
        }

    @staticmethod
    def str2site(site: str):
        site = site.lower()
        for sitecls in LOADED_SITES:
            if sitecls.site and site == sitecls.site.lower():
                return sitecls
            if sitecls.siteslug and site == sitecls.siteslug.lower():
                return sitecls
            if site in sitecls.aliases:
                return sitecls
        return None

    @staticmethod
    def createInstance(username: str, site: str | None = None):
        if site:
            site_cls = Bot.str2site(site)
            if site_cls:
                return site_cls(username)
            else:
                raise Exception('No such site')
        return None


class RoomIdBot(Bot):
    def __init__(self, username, room_id=None):
        self.room_id = None
        super().__init__(username)

        if room_id and username:
            self.room_id = room_id

        if self.room_id is None and username.isnumeric():  # Username might be the room ID
            username_real = self.getUsernameFromRoomId(username)
            if username_real is not None:  # Username might not be the room ID even though it is numeric
                self.logger.debug(f'Found username: {username_real}')
                self.room_id = username
                self.setUsername(username_real)

        if self.room_id is None:  # We need to get the room ID
            self.room_id = self.getRoomIdFromUsername(username)
            if self.room_id:
                self.logger.debug(f'Found room ID: {self.room_id}')

        if self.room_id is None:  # Still no room ID, streamer probably does not exist
            self.logger.warning('Room ID not found')
            self.sc = Status.NOTEXIST

        self.logger = self.getLogger()
        self.url = self.getWebsiteURL()

    @classmethod
    def fromConfig(cls, data):
        instance = cls(username=data['username'], room_id=data.get('room_id'))
        instance.running = data.get('running', True)
        return instance

    def export(self):
        data = super().export()
        data['room_id'] = self.room_id
        return data

    def getRoomIdFromUsername(self, username):
        return None

    def getUsernameFromRoomId(self, room_id):
        return None
