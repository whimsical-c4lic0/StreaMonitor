import json
import logging

import pytest

from streamonitor.enums import Status
from streamonitor.sites.stripchat import StripChat
from streamonitor.sites.stripchat_vr import StripChatVR


def test_mouflon_key_cache_is_shared_with_subclasses(monkeypatch, tmp_path):
    """A subclass must fill the cache used by StripChat.getMouflonDecKey().

    ``_load_mouflon_cache`` is called on the instance's class, so constructing
    a StripChatVR used to populate ``StripChatVR._mouflon_keys`` while the
    playlist parser looked the key up on ``StripChat``.  The result was an
    empty ``getVideoUrl()`` for every VR stream.
    """
    cache_file = tmp_path / 'stripchat_mouflon_keys.json'
    cache_file.write_text(json.dumps({'pkey123': 'plain123'}))
    monkeypatch.setattr(StripChat, '_mouflon_keys', None)
    monkeypatch.setattr(StripChatVR, '_mouflon_keys', None)
    monkeypatch.setattr(StripChat, '_mouflon_cache_filename', str(cache_file))

    StripChatVR._load_mouflon_cache()

    assert StripChat._mouflon_keys == {'pkey123': 'plain123'}
    assert StripChat.getMouflonDecKey('pkey123') == 'plain123'
    document = '#EXTM3U\n#EXT-X-MOUFLON:PSCH:v2:pkey123\n'
    assert StripChat._getMouflonFromM3U(document) == ('v2', 'pkey123', 'plain123')


@pytest.mark.parametrize('site', [StripChat, StripChatVR])
@pytest.mark.parametrize(
    ('cam', 'model_flags', 'expected'),
    [
        ({'isCamAvailable': True}, {'isOnline': True}, Status.PUBLIC),
        ({'isCamAvailable': True}, {'isOnline': False}, Status.UNKNOWN),
        ({'isCamAvailable': True}, {}, Status.UNKNOWN),
        ({'isCamAvailable': False}, {'isOnline': True}, Status.UNKNOWN),
        ({}, {'isOnline': True}, Status.UNKNOWN),
        ({'isCamAvailable': True, 'isCamActive': True}, {}, Status.PUBLIC),
        ({'isCamAvailable': True, 'isCamActive': False}, {'isOnline': True}, Status.UNKNOWN),
    ],
)
def test_public_status_uses_online_when_cam_active_is_missing(monkeypatch, site, cam, model_flags, expected):
    bot = site.__new__(site)
    bot.username = 'example'
    bot.logger = logging.getLogger(__name__)
    data = {'cam': cam, 'user': {'user': {'status': 'public', 'isVr': True, **model_flags}}}
    monkeypatch.setattr(bot, '_getStatusData', lambda username: data)

    assert bot.getStatus() == expected
