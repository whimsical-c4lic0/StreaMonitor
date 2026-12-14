"""Offline regressions for failures at capture and publication boundaries."""

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from streamonitor import bot as bot_module
from streamonitor.bot import Bot
from streamonitor.downloaders import publication
from streamonitor.downloaders.recording import remux
from streamonitor.sites.myfreecams import MyFreeCams
from streamonitor.sites.stripchat_vr import StripChatVR

FFMPEG = shutil.which('ffmpeg') or ''
FFPROBE = shutil.which('ffprobe') or ''


@pytest.fixture
def bot(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, 'DOWNLOADS_DIR', str(tmp_path))
    monkeypatch.setattr(bot_module, 'CONTAINER', 'mp4')
    monkeypatch.setattr(bot_module, 'SEGMENT_TIME', None)
    instance = object.__new__(Bot)
    instance.username = 'test'
    instance.siteslug = 'test'
    instance.logger = logging.getLogger('capture-recovery')
    instance.recording_base = None
    instance.recording_parts = []
    Path(instance.outputFolder).mkdir()
    return instance


@pytest.fixture
def video(bot, monkeypatch):
    if not FFMPEG or not FFPROBE:
        pytest.skip('requires ffmpeg and ffprobe')
    monkeypatch.setattr(bot_module, 'FFMPEG_PATH', FFMPEG)
    path = Path(bot.outputFolder) / 'show.mp4'
    subprocess.run(
        [
            FFMPEG,
            '-v',
            'error',
            '-f',
            'lavfi',
            '-i',
            'testsrc2=size=160x120:rate=15:duration=4',
            '-c:v',
            'libx264',
            '-g',
            '15',
            '-bf',
            '0',
            str(path),
        ],
        check=True,
    )
    return path


def frames(path):
    return int(
        subprocess.check_output(
            [
                FFPROBE,
                '-v',
                'error',
                '-count_frames',
                '-show_entries',
                'stream=nb_read_frames',
                '-of',
                'csv=p=0',
                str(path),
            ]
        )
    )


def test_torn_fragment_recovers_only_complete_video(bot, video):
    capture = video.with_name('partial.capture.mp4')
    subprocess.run(
        [FFMPEG, '-v', 'error', '-i', video, '-c', 'copy', '-movflags', '+frag_keyframe', capture], check=True
    )
    data = capture.read_bytes()
    last = data.rindex(b'moof') - 4
    torn = data[: (last + len(data)) // 2]
    capture.write_bytes(torn)
    bot.recoverOrphanedRecordings()
    assert frames(video.with_name('partial.mp4')) == 45
    assert capture.read_bytes() == torn


def test_late_corruption_preserves_both_inputs(bot, video):
    part = video.with_name('show.part1.mp4')
    packet = json.loads(subprocess.check_output([FFPROBE, '-v', 'error', '-show_packets', '-of', 'json', video]))[
        'packets'
    ][45]
    original = video.read_bytes()
    pos, size = int(packet['pos']), int(packet['size'])
    damaged = original[: pos + 5] + b'\xff' * (size - 5) + original[pos + size :]
    part.write_bytes(damaged)
    assert bot._isReadablePart(str(part))
    bot.recoverOrphanedRecordings()
    assert video.read_bytes() == original
    assert part.read_bytes() == damaged


def test_interrupted_merge_never_appends_twice(bot, video, monkeypatch):
    part = video.with_name('show.part1.mp4')
    shutil.copyfile(video, part)
    unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        if path == part:
            raise OSError('interrupted cleanup')
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, 'unlink', interrupt)
        bot._consolidateParts(str(video), [str(video), str(part)])
    assert frames(video) == 120 and part.exists()
    bot.recoverOrphanedRecordings()
    assert frames(video) == 120 and not part.exists()
    assert not list(video.parent.glob('.streamonitor-*'))


@pytest.mark.skipif(os.name == 'nt', reason='POSIX link failure injection')
def test_interrupted_segments_resume_publication(bot, video, monkeypatch):
    source = video.rename(video.with_name('show.easystream.mp4'))
    link = os.link

    def interrupt(src, dest):
        if dest.name == 'show_001.mp4':
            raise OSError('interrupted publication')
        link(src, dest)

    with monkeypatch.context() as m:
        m.setattr(os, 'link', interrupt)
        assert not remux(source, video, ffmpeg=FFMPEG, timeout=10, segment_time=1)
    assert source.exists() and video.with_name('show_000.mp4').exists()
    bot.recoverOrphanedRecordings()
    assert not source.exists()
    assert [frames(p) for p in sorted(video.parent.glob('show_*.mp4'))] == [15] * 4


def test_later_segments_do_not_hide_earlier_capture(bot, video, monkeypatch):
    source = video.rename(video.with_name('show.agora.mp4'))
    later = video.with_name('show_part2_00000.mp4')
    later.write_bytes(b'later')
    monkeypatch.setattr(bot_module, 'SEGMENT_TIME', 1)
    bot.recoverOrphanedRecordings()
    assert not source.exists() and later.read_bytes() == b'later'
    assert frames(video.with_name('show_000.mp4')) == 15


def test_readded_bot_waits_for_open_capture(bot, monkeypatch):
    capture = Path(bot.outputFolder) / 'show.capture.mp4'
    bot.running, bot.quitting = True, False
    monkeypatch.setattr(bot, '_sleep', lambda _: bot.stop(None, None, thread_too=True))
    bot.stopDownload = None
    with publication.recording_lock(bot.outputFolder), capture.open('wb') as writer:
        bot.run()
        writer.write(b'more')
    assert capture.read_bytes() == b'more'
    with publication.recording_lock(bot.outputFolder):
        assert not getattr(bot, '_recoveredRecordings', False)


def test_restart_discards_uncommitted_stage_and_preserves_collision(bot):
    parent = Path(bot.outputFolder)
    abandoned = parent / '.streamonitor-abcdefgh'
    abandoned.mkdir()
    (abandoned / 'unfinished.mp4').write_bytes(b'partial')
    publication.resume_publications(parent)
    assert not abandoned.exists()

    capture = parent / 'show.capture.mp4'
    capture.write_bytes(b'raw')
    target = parent / 'show.mp4'
    with publication.staging(parent) as stage:
        output = stage / target.name
        output.write_bytes(b'final')
        target.write_bytes(b'other recording')
        with pytest.raises(FileExistsError):
            publication.publish(stage, [output], [capture])
    assert target.read_bytes() == b'other recording'
    assert capture.read_bytes() == b'raw'
    target.rename(parent / 'other.mp4')
    publication.resume_publications(parent)
    assert target.read_bytes() == b'final' and not capture.exists()


@pytest.mark.parametrize('settings', [{}, {'frameFormat': 'UNKNOWN', 'stereoPacking': 'LR', 'horizontalAngle': 180}])
def test_optional_vr_suffix(tmp_path, settings, monkeypatch):
    monkeypatch.setattr(bot_module, 'DOWNLOADS_DIR', str(tmp_path))
    monkeypatch.setattr('streamonitor.sites.stripchat_vr.VR_FORMAT_SUFFIX', True)
    streamer = object.__new__(StripChatVR)
    streamer.username = 'test'
    streamer.recording_base = None
    streamer.lastInfo = {'broadcastSettings': {'vrCameraSettings': settings}}
    assert Path(streamer.nextRecordingFilename()).stem.startswith('test-')


def test_stop_during_cmaf_lookup_cleans_playlist(tmp_path, monkeypatch):
    monkeypatch.setattr(bot_module, 'DOWNLOADS_DIR', str(tmp_path))
    streamer = MyFreeCams('test')
    streamer.running = True
    streamer.getVideo = Mock()
    monkeypatch.setattr(streamer, 'selectCmafMaster', lambda *args: '#EXTM3U')

    def lookup():
        streamer.stop(None, None, thread_too=True)
        streamer.videoUrl = streamer.getCmafPlaylist('https://example.invalid/', master_text='#EXTM3U')
        return bot_module.Status.PUBLIC

    streamer.getStatus = lookup
    streamer.run()
    assert isinstance(streamer.videoUrl, Path) and not streamer.videoUrl.exists()
    streamer.getVideo.assert_not_called()
