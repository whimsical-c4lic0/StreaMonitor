import logging

import pytest

from streamonitor.enums import Status
from streamonitor.sites.stripchat import StripChat
from streamonitor.sites.stripchat_vr import StripChatVR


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
