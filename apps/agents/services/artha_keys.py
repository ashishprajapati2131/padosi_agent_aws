"""Each hired Artha agent's own API key: kept encrypted, used only from the server, never shown.

The key reaches only its agent's routes and only its customer's data (Artha enforces that), so the
agent dashboards call Artha with it instead of widening the partner API. Hires made before keys
were kept get a fresh key from Artha the first time they are needed.
"""

import base64
import datetime
import hashlib

from django.conf import settings

from apps.agents.services import artha_client
from apps.agents.services.artha_client import ArthaError


def _fernet():
    # Imported here: a missing package breaks only the agent dashboards, never the site.
    from cryptography.fernet import Fernet

    digest = hashlib.sha256(f"artha-agent-key:{settings.SECRET_KEY}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def seal(raw_key):
    return _fernet().encrypt(raw_key.encode()).decode()


def unseal(sealed):
    """The key, or "" when it cannot be read (SECRET_KEY changed): a fresh one is then fetched."""
    from cryptography.fernet import InvalidToken

    try:
        return _fernet().decrypt(sealed.encode()).decode()
    except (InvalidToken, ValueError):
        return ""


def running_hires(agent, artha_agent_ids):
    """The agent's hires of these Artha agents that are live on Artha right now, longest-running first."""
    from apps.agents.models import ArthaAgentHire

    return ArthaAgentHire.objects.filter(
        agent=agent,
        status="active",
        artha_agent_id__in=artha_agent_ids,
        ends_at__gt=datetime.datetime.now(),
        artha_hire_id__isnull=False,
    ).order_by("-ends_at")


def agent_key(agent, artha_agent_ids, fresh=False):
    """The key of the agent's running hire of one of these Artha agents, or None without one."""
    from apps.agents.models import ArthaAgentHire

    hires = running_hires(agent, artha_agent_ids)
    if not fresh:
        for hire in hires.exclude(api_key_enc=""):
            raw = unseal(hire.api_key_enc)
            if raw:
                return raw
    hire = hires.first()
    if not hire:
        return None
    raw = artha_client.new_hire_key(hire.artha_hire_id)["apiKey"]
    ArthaAgentHire.objects.filter(artha_hire_id=hire.artha_hire_id).update(
        api_key_enc=seal(raw)
    )
    return raw


def agent_call(agent, artha_agent_ids, method, path, params=None, json=None):
    """Calls the hired agent's own API. Raises LookupError when the agent is not hired.

    A stored key Artha no longer accepts (reissued elsewhere) is replaced once, then retried.
    """
    key = agent_key(agent, artha_agent_ids)
    if not key:
        raise LookupError("not hired")
    try:
        return artha_client.agent_call(key, method, path, params=params, json=json)
    except ArthaError as exc:
        if exc.status != 401:
            raise
    return artha_client.agent_call(
        agent_key(agent, artha_agent_ids, fresh=True),
        method,
        path,
        params=params,
        json=json,
    )
