"""Relay HLS requests through a browser-impersonating HTTP client.

FFmpeg remains responsible for playlist scheduling, synchronization and muxing;
only the HTTP transport is replaced. The relay is private to one recording.
"""

import hashlib
import os
import re
import secrets
import threading
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urljoin, urlsplit

from curl_cffi import requests

from streamonitor.downloaders.ffmpeg import getVideoFfmpeg


def _rewrite_playlist(text, source_url, relay_url):
    def rewrite(uri, is_playlist=False):
        absolute = urljoin(source_url, uri)
        if urlsplit(absolute).scheme not in ('http', 'https'):
            raise ValueError('unsupported HLS URI scheme')
        return relay_url(absolute, is_playlist)

    result = []
    next_is_playlist = False
    for line in text.splitlines(keepends=True):
        if line.startswith('#'):
            if line.startswith('#EXT-X-STREAM-INF:'):
                next_is_playlist = True
            is_playlist = line.startswith(('#EXT-X-MEDIA:', '#EXT-X-I-FRAME-STREAM-INF:', '#EXT-X-RENDITION-REPORT:'))
            line = re.sub(r'\bURI="([^"]+)"', lambda match: 'URI="' + rewrite(match.group(1), is_playlist) + '"', line)
        elif line.strip():
            line = rewrite(line.strip(), next_is_playlist) + ('\n' if line.endswith('\n') else '')
            next_is_playlist = False
        result.append(line)
    return ''.join(result)


def _is_playlist(response):
    return (
        response.content.lstrip().startswith((b'#EXTM3U', b'\xef\xbb\xbf#EXTM3U'))
        or 'mpegurl' in response.headers.get('Content-Type', '').lower()
    )


def getVideoBrowserHLS(self, url, filename, *, select_master=None):
    token = secrets.token_urlsafe(24)
    headers = dict(self.headers)
    headers.setdefault('Referer', 'https://chaturbate.com/')
    cookies = self.cookies
    logger = self.logger
    urls = OrderedDict()
    urls_lock = threading.Lock()
    initial = ''
    local_master = None
    if isinstance(url, os.PathLike):
        try:
            with open(url, encoding='utf-8') as playlist:
                local_master = playlist.read()
        finally:
            try:
                os.unlink(url)
            except OSError:
                pass

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_GET(self):
            prefix = '/' + token + '/'
            path = urlsplit(self.path).path
            if not path.startswith(prefix):
                self.send_error(404)
                return
            try:
                key = path[len(prefix) :].rsplit('.', 1)[0]
                if key == 'master' and local_master is not None:
                    content = _rewrite_playlist(local_master, '', relay_url).encode()
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/vnd.apple.mpegurl')
                    self.send_header('Content-Length', str(len(content)))
                    self.end_headers()
                    self.wfile.write(content)
                    return
                with urls_lock:
                    upstream, is_playlist = urls[key]
                    urls.move_to_end(key)
                if urlsplit(upstream).scheme not in ('http', 'https'):
                    raise ValueError('unsupported URL')
                request_headers = dict(headers)
                if not is_playlist and self.headers.get('Range'):
                    request_headers['Range'] = self.headers['Range']
                with requests.Session(impersonate='chrome') as session:
                    response = session.get(upstream, headers=request_headers, cookies=cookies, timeout=(10, 30))
                    is_playlist = is_playlist or _is_playlist(response)
                    if is_playlist and response.status_code == 206:
                        if 'Range' in request_headers:
                            del request_headers['Range']
                            response = session.get(upstream, headers=request_headers, cookies=cookies, timeout=(10, 30))
                        if response.status_code == 206:
                            self.send_error(502, 'Upstream returned a partial playlist')
                            return
                    content = response.content
                    rewritten = is_playlist and response.status_code == 200
                    if rewritten:
                        text = content.decode('utf-8-sig')
                        if select_master is not None and path == urlsplit(initial).path:
                            try:
                                text = select_master(response.url, text) or text
                            except Exception as exc:
                                logger.warning(
                                    'CMAF resolution selection failed (%s); using the full master', type(exc).__name__
                                )
                        content = _rewrite_playlist(text, response.url, relay_url).encode()
                if response.status_code >= 400:
                    logger.warning('HLS relay upstream returned HTTP %s', response.status_code)
                self.send_response(response.status_code)
                forwarded_headers = (
                    ('Content-Type',) if rewritten else ('Content-Type', 'Content-Range', 'Accept-Ranges')
                )
                for name in forwarded_headers:
                    value = response.headers.get(name)
                    if value:
                        self.send_header(name, value)
                self.send_header('Content-Length', str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as exc:
                logger.error('HLS relay request failed: %s', type(exc).__name__)
                try:
                    self.send_error(502)
                except (BrokenPipeError, ConnectionResetError):
                    pass

    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    server.daemon_threads = True

    def relay_url(upstream, is_playlist=False):
        suffix = os.path.splitext(urlsplit(upstream).path)[1].lower()
        is_playlist = is_playlist or suffix == '.m3u8'
        key = hashlib.sha256(f'{is_playlist}:{upstream}'.encode()).hexdigest()
        with urls_lock:
            urls[key] = upstream, is_playlist
            urls.move_to_end(key)
            while len(urls) > 8192:
                urls.popitem(last=False)
        if is_playlist:
            suffix = '.m3u8'
        elif not re.fullmatch(r'\.[a-z0-9]{1,8}', suffix):
            suffix = '.bin'
        return f'http://127.0.0.1:{server.server_port}/{token}/{key}{suffix}'

    thread = threading.Thread(target=server.serve_forever, name='HLS-relay', daemon=True)
    thread.start()
    try:
        initial = (
            f'http://127.0.0.1:{server.server_port}/{token}/master.m3u8'
            if local_master is not None
            else relay_url(str(url), is_playlist=True)
        )
        return getVideoFfmpeg(self, initial, filename)
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
