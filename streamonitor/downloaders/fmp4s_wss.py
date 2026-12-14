import json
import os
from contextlib import closing
from threading import Event, Thread

from websocket import create_connection

from parameters import DEBUG, FFMPEG_PATH, FFMPEG_REMUX_TIMEOUT, HLS_STOP_DEADLINE, SEGMENT_TIME
from streamonitor.downloaders.recording import remux, wait_for_capture


def getVideoWSSVR(self, url, filename):
    cancel = Event()
    tmpfilename = os.path.splitext(filename)[0] + '.tmp.mp4'
    error = False

    def execute():
        nonlocal error
        try:
            with (
                open(tmpfilename, 'xb') as outfile,
                closing(create_connection(url.replace('fmp4s://', 'wss://'), timeout=10)) as conn,
            ):
                conn.send('{"url":"stream/hello","version":"0.0.1"}')
                while not cancel.is_set():
                    message = json.loads(conn.recv())
                    if message.get('url') == 'stream/qual':
                        conn.send('{"quality":"test","url":"stream/play","version":"0.0.1"}')
                        break
                    if message.get('message') == 'ping':
                        error = True
                        return
                while not cancel.is_set():
                    data = conn.recv()
                    if cancel.is_set():
                        return
                    if not isinstance(data, bytes) or not data:
                        error = True
                        return
                    outfile.write(data)
        except Exception as exc:
            # A reconnect has its own initialization segment. Let the bot start
            # a new part instead of appending a second MP4 header to this one.
            if not cancel.is_set():
                error = True
                self.logger.warning(f'WebSocket recording interrupted: {type(exc).__name__}')

    worker = Thread(target=execute, daemon=True)
    self.stopDownload = cancel.set
    try:
        if not getattr(self, 'running', True) or os.path.exists(tmpfilename):
            return False
        worker.start()
        if not wait_for_capture(worker, cancel, HLS_STOP_DEADLINE):
            self.logger.error('WebSocket downloader did not stop; keeping capture for recovery')
            return False
    finally:
        self.stopDownload = None

    if not os.path.isfile(tmpfilename):
        return False
    if not os.path.getsize(tmpfilename):
        os.unlink(tmpfilename)
        return False
    saved = remux(
        tmpfilename,
        filename,
        ffmpeg=FFMPEG_PATH,
        timeout=FFMPEG_REMUX_TIMEOUT,
        logger=self.logger,
        segment_time=SEGMENT_TIME,
        input_options=('-ignore_editlist', '1'),
        debug=DEBUG,
    )
    return saved and not error
