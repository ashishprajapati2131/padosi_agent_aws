"""Admin → Communications → What's New popup: save, validation and who may open it."""

import datetime
from unittest.mock import patch

from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.test import RequestFactory, TestCase

from apps.admin_panel.models.admin_auth import Admin
from apps.admin_panel.test_rbac_snapshot import _Gate
from apps.admin_panel.views.whats_new import whats_new_settings
from apps.agents.services import whats_new

URL = "/admin/agent/whats-new/"


def _later(hours=48):
    return (datetime.datetime.now() + datetime.timedelta(hours=hours)).strftime(
        "%Y-%m-%dT%H:%M"
    )


class WhatsNewAdminTests(TestCase):
    def setUp(self):
        cache.clear()  # SiteSetting reads through the cache

    def _post(self, **data):
        form = {
            "enabled": "on",
            "title": "New this week",
            "items": "Feature one\nFeature two | /agent/qr/",
            "expires_at": _later(),
        }
        form.update(data)
        request = RequestFactory().post(
            URL, {k: v for k, v in form.items() if v is not None}
        )
        SessionMiddleware(lambda r: None).process_request(request)
        request._messages = FallbackStorage(request)
        with patch(
            "apps.admin_panel.views.whats_new._get_admin_from_session", return_value=3
        ):
            return whats_new_settings(request)

    def test_save_stores_items_links_and_expiry(self):
        resp = self._post(
            items="Feature one\nFeature two | /agent/qr/\n\nBad link | javascript:alert(1)"
        )
        self.assertEqual(resp.status_code, 302)
        cfg = whats_new.get_config()
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["title"], "New this week")
        self.assertEqual(
            cfg["items"],
            [
                {"text": "Feature one", "url": ""},
                {"text": "Feature two", "url": "/agent/qr/"},
                {"text": "Bad link", "url": ""},
            ],
        )
        self.assertIsNotNone(whats_new.live_popup())

    def test_switch_off_keeps_content_and_version(self):
        self._post()
        version = whats_new.get_config()["version"]
        self._post(enabled=None)
        cfg = whats_new.get_config()
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["version"], version)
        self.assertIsNone(whats_new.live_popup())

    def test_new_content_gets_new_version(self):
        self._post()
        version = whats_new.get_config()["version"]
        self._post(expires_at=_later(72))
        self.assertEqual(
            whats_new.get_config()["version"], version
        )  # only the expiry moved
        self._post(items="Another feature")
        self.assertNotEqual(whats_new.get_config()["version"], version)

    def test_rejects_missing_fields_and_past_expiry(self):
        for bad in (
            {"title": ""},
            {"items": "  \n "},
            {"expires_at": "soon"},
            {"expires_at": _later(-1)},
        ):
            resp = self._post(**bad)
            self.assertEqual(resp.status_code, 200, bad)
        self.assertEqual(whats_new.get_config()["version"], "")

    def test_only_notifications_staff_and_super_admin_reach_it(self):
        gate = _Gate()

        def staff(perms):
            return Admin(id=2, name="T", email="t@x", role="staff", permissions=perms)

        self.assertTrue(gate.reaches(URL, staff(["notifications"])))
        self.assertTrue(
            gate.reaches(URL, Admin(id=1, name="S", email="s@x", role="super"))
        )
        self.assertFalse(gate.reaches(URL, staff(["content", "agents"])))
        self.assertFalse(gate.reaches(URL, None))
