import logging
from types import SimpleNamespace

import requests

from streamonitor.downloaders import hls_relay


def test_playlist_rewrites_relative_and_attribute_uris():
    playlist = '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:1,\n../video.m4s?secret=1\n'
    rewritten = hls_relay._rewrite_playlist(
        playlist, 'https://example.com/live/index.m3u8', lambda url, is_playlist: '[' + url + ']'
    )
    assert 'URI="[https://example.com/live/init.mp4]"' in rewritten
    assert '[https://example.com/video.m4s?secret=1]' in rewritten


def test_relay_serves_local_master_and_hides_upstream_url(tmp_path, monkeypatch):
    master = tmp_path / 'master.m3u8'
    master.write_text('#EXTM3U\nhttps://example.com/video.m3u8?token=secret\n')
    bot = SimpleNamespace(headers={'User-Agent': 'test'}, cookies={}, logger=logging.getLogger('relay-test'))
    seen = []

    def fake_ffmpeg(bot, url, filename):
        response = requests.get(url, timeout=5)
        assert response.status_code == 200
        assert 'secret' not in response.text
        assert 'example.com' not in response.text
        assert '.m3u8' in response.text
        seen.append(url)
        return True

    monkeypatch.setattr(hls_relay, 'getVideoFfmpeg', fake_ffmpeg)
    assert hls_relay.getVideoBrowserHLS(bot, master, 'out.mp4')
    assert seen
    assert not master.exists()
