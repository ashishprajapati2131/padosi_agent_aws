"""The "What's new" popup on the agent dashboard.

Admin form: apps/admin_panel/views/whats_new.py. Shown once per content version (Agent.whats_new_seen).
"""

import datetime
import hashlib
import json

from apps.home.models.site_setting import SiteSetting

SETTING = "agent_whats_new"
MAX_ITEMS = 12
MAX_TITLE = 120
MAX_TEXT = 200
MAX_URL = 300


def safe_url(url):
    """A site path ("/agent/...") or an https link; anything else (javascript:, //host) is dropped."""
    url = (url or "").strip()[:MAX_URL]
    if (url.startswith("/") and not url.startswith("//")) or url.startswith("https://"):
        return url
    return ""


def parse_items(text):
    """One feature per line, optionally "Feature text | link"."""
    items = []
    for line in (text or "").splitlines():
        label, _, url = line.partition("|")
        label = label.strip()[:MAX_TEXT]
        if label:
            items.append({"text": label, "url": safe_url(url)})
    return items[:MAX_ITEMS]


def get_config():
    saved = SiteSetting.get_value(SETTING, {}) or {}
    if not isinstance(saved, dict):
        saved = {}
    return {
        "enabled": saved.get("enabled") is True,
        "title": str(saved.get("title") or ""),
        "items": [
            i for i in saved.get("items") or [] if isinstance(i, dict) and i.get("text")
        ],
        "expires_at": str(saved.get("expires_at") or ""),
        "version": str(saved.get("version") or ""),
    }


def save_config(enabled, title, items, expires_at):
    """expires_at: a naive datetime (USE_TZ=False). The version changes only when the title or items change,
    so switching it off/on or moving the expiry does not show it again to agents who closed it."""
    title = title.strip()[:MAX_TITLE]
    content = json.dumps([title, items], ensure_ascii=False, sort_keys=True)
    SiteSetting.set_value(
        SETTING,
        {
            "enabled": bool(enabled),
            "title": title,
            "items": items,
            "expires_at": expires_at.isoformat(timespec="minutes"),
            "version": hashlib.sha256(content.encode()).hexdigest()[:16],
        },
        group="general",
    )


def live_popup():
    """The config while it is switched on, has items and has not expired; else None."""
    cfg = get_config()
    if not (cfg["enabled"] and cfg["items"]):
        return None
    try:
        expires_at = datetime.datetime.fromisoformat(cfg["expires_at"])
    except ValueError:
        return None
    return cfg if datetime.datetime.now() < expires_at else None


def popup_for(agent):
    """What the dashboard shows this agent: the live popup unless they already closed this version."""
    cfg = live_popup()
    if cfg and agent and agent.whats_new_seen != cfg["version"]:
        return cfg
    return None
