"""Public site origin used in links inside WhatsApp messages."""
import os
from urllib.parse import urlparse

from django.conf import settings

from apps.agents.services.og_urls import CANONICAL_PADOSI_ORIGIN

_LOCAL_HOSTS = {'localhost', '127.0.0.1', '0.0.0.0', '::1'}


def bot_site_url():
    """
    WA_BOT_SITE_URL, then APP_URL. A localhost value is always ignored, DEBUG or not: these links
    are opened on the agent's phone, where localhost never works (production once ran with
    DEBUG=True and sent http://localhost:8000 profile links).
    """
    for candidate in (os.environ.get('WA_BOT_SITE_URL', ''), getattr(settings, 'APP_URL', '')):
        url = (candidate or '').strip().rstrip('/')
        if url and (urlparse(url).hostname or '').lower() not in _LOCAL_HOSTS:
            return url
    return CANONICAL_PADOSI_ORIGIN
