"""Shared lifecycle for captured media and offline FFmpeg outputs."""

import json
import logging
import os
import struct
import subprocess
from pathlib import Path

from parameters import FFMPEG_PROBE_TIMEOUT
from streamonitor.downloaders.process import format_failure, run_bounded
from streamonitor.downloaders.publication import publish, staging


def wait_for_capture(worker, cancel, deadline):
    """The shutdown deadline starts at cancellation, not at stream startup."""
    while worker.is_alive() and not cancel.is_set():
        worker.join(0.25)
    if worker.is_alive():
        worker.join(deadline)
    return not worker.is_alive()


def probe_media(path, ffmpeg):
    """Return stream layout and frame counts from the index, without decoding the whole show."""
    binary = Path(ffmpeg)
    probe = binary.with_name('ffprobe' + binary.suffix)
    try:
        result = run_bounded(
            [
                str(probe) if probe.is_file() else 'ffprobe',
                '-v',
                'error',
                '-show_entries',
                'stream=codec_type,codec_name,width,height,sample_rate,channels,time_base,nb_frames',
                '-of',
                'json',
                str(path),
            ],
            timeout=FFMPEG_PROBE_TIMEOUT,
            stdout=subprocess.PIPE,
        )
        if not result.ok or result.stderr or not result.stdout:
            return None
        streams = json.loads(result.stdout)['streams']
        counts = [int(s.pop('nb_frames', 0)) for s in streams]
        if any(s.get('codec_type') == 'video' and s.get('width') and s.get('height') for s in streams):
            return streams, counts
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def decodes(path, ffmpeg, timeout, logger):
    """A readable index and correct packet count do not prove the payload decodes."""
    result = run_bounded(
        [
            ffmpeg,
            '-nostdin',
            '-v',
            'error',
            '-xerror',
            '-i',
            str(path),
            '-map',
            '0:v:0',
            '-map',
            '0:a:0?',
            '-f',
            'null',
            '-',
        ],
        timeout=timeout,
    )
    if result.ok and not result.stderr:
        return True
    logger.error(f'Playback validation failed for {path}: {format_failure(result)}')
    return False


def _complete_prefix(source):
    """Find a torn final MP4 box by walking top-level sizes, never scanning payloads."""
    length = source.stat().st_size
    complete = 0
    indexed = pending = False
    with source.open('rb') as stream:
        while stream.tell() < length:
            start = stream.tell()
            header = stream.read(8)
            if len(header) < 8:
                return complete
            size, kind = struct.unpack('>I4s', header)
            if size == 1:
                extended = stream.read(8)
                if len(extended) < 8:
                    return complete
                size = int.from_bytes(extended, 'big')
            elif size == 0:
                size = length - start
            if size < stream.tell() - start or size > length - start:
                return complete
            stream.seek(start + size)
            if kind == b'moov':
                indexed = True
            elif kind == b'moof':
                pending = True
            elif kind == b'mdat' and indexed:
                complete = stream.tell()
                pending = False
    return complete if pending else 0


def _copy_prefix(source, dest, remaining):
    with source.open('rb') as src, dest.open('xb') as dst:
        while remaining:
            block = src.read(min(remaining, 1024 * 1024))
            if not block:
                raise OSError('Capture shortened during recovery')
            dst.write(block)
            remaining -= len(block)


def remux(
    source,
    target,
    *,
    ffmpeg,
    timeout,
    logger=None,
    segment_time=None,
    segment_pattern=None,
    input_options=(),
    minimum_size=1,
    debug=False,
):
    """Publish only complete outputs. Keep the original on any FFmpeg failure."""
    logger = logger or logging.getLogger(__name__)
    source, target = Path(source), Path(target)
    try:
        if not source.is_file() or not source.stat().st_size:
            return False
        if target.exists():
            logger.warning(f'Output already exists for {source.name}, retaining source')
            return False
        target.parent.mkdir(parents=True, exist_ok=True)
        # Same filesystem as the destination, including when downloads are on
        # a separate volume. The public filename never contains a partial mux.
        with staging(target.parent) as folder:
            prefix = _complete_prefix(source) if source.suffix == '.mp4' else 0
            media = source
            if prefix:
                logger.warning(f'Recovering complete fragments from {source.name}; retaining torn original')
                media = folder / 'prefix.input'
                _copy_prefix(source, media, prefix)
            cmd = [
                ffmpeg,
                '-nostdin',
                '-hide_banner',
                '-loglevel',
                'error',
                '-xerror',
                *input_options,
                '-i',
                str(media),
                '-map',
                '0:v:0',
                '-map',
                '0:a:0?',
                '-c',
                'copy',
                '-abort_on',
                'empty_output_stream',
            ]
            name = target.name
            if segment_time is not None:
                cmd.extend(['-f', 'segment', '-reset_timestamps', '1', '-segment_time', str(segment_time)])
                name = segment_pattern or f'{target.stem}_%03d{target.suffix}'
            elif target.suffix.lower() == '.mp4':
                cmd.extend(['-movflags', '+faststart'])
            cmd.append(os.path.join(folder, name))
            result = run_bounded(cmd, timeout=timeout)
            if debug and result.stderr:
                Path(str(target) + '.postprocess_stderr.log').write_bytes(result.stderr)
            if result.timed_out or result.returncode or result.stderr:
                logger.error(f'Could not finalize {source.name}, retaining source: {format_failure(result)}')
                return False
            outputs = sorted(p for p in folder.iterdir() if p != media)
            if not outputs or any(
                not p.is_file() or p.stat().st_size < minimum_size or not probe_media(p, ffmpeg) for p in outputs
            ):
                logger.error(f'No complete output for {source.name}, retaining source')
                return False
            if any((target.parent / p.name).exists() for p in outputs):
                logger.warning(f'Output already exists for {source.name}, retaining source')
                return False
            if prefix and not all(decodes(p, ffmpeg, timeout, logger) for p in outputs):
                return False
            publish(folder, outputs, [] if prefix else [source])
        return True
    except OSError as exc:
        logger.error(f'Could not finalize {source.name}: {exc}')
        return False
