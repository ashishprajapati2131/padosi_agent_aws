"""Agent dashboard "What's new" popup: shown while on and not expired, once per version."""

import datetime

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from apps.agents.models import Agent, AgentSubscription
from apps.agents.services import whats_new

POPUP = 'id="whatsNewContent"'


class WhatsNewDashboardTests(TestCase):
    def setUp(self):
        cache.clear()  # SiteSetting reads through the cache
        self.user = User.objects.create_user("wn@test.com", "wn@test.com", "x")
        self.agent = Agent.objects.create(
            user=self.user,
            fullname="Wn Agent",
            email="wn@test.com",
            mobile="9000000881",
            status="active",
            plan_type="professional",
        )
        AgentSubscription.objects.create(
            agent=self.agent,
            selected_plan="Professional Plan",
            registration_amount=2999,
            payment_status="completed",
            status="active",
            razorpay_order_id="order_TESTWHATSNEW1",
            razorpay_payment_id="pay_TESTWHATSNEW1",
        )
        self.client.force_login(self.user)

    def _publish(self, enabled=True, hours=24, title="New for you", items=None):
        items = items or [{"text": "<b>Bold</b> & new", "url": "/agent/qr/"}]
        whats_new.save_config(
            enabled,
            title,
            items,
            datetime.datetime.now() + datetime.timedelta(hours=hours),
        )
        return whats_new.get_config()["version"]

    def _dashboard(self):
        resp = self.client.get(reverse("agents:agent_dashboard"))
        self.assertEqual(resp.status_code, 200)
        return resp

    def _close(self, version):
        return self.client.post(
            reverse("agents:agent_whats_new_seen"), {"version": version}
        )

    def test_shown_escaped_while_on(self):
        self._publish()
        resp = self._dashboard()
        self.assertContains(resp, POPUP)
        self.assertContains(resp, "&lt;b&gt;Bold&lt;/b&gt; &amp; new")
        self.assertNotContains(resp, "<b>Bold</b>")

    def test_not_shown_when_off_or_expired(self):
        self._publish(enabled=False)
        self.assertNotContains(self._dashboard(), POPUP)
        self._publish(hours=-1)
        self.assertNotContains(self._dashboard(), POPUP)

    def test_shown_once_per_version(self):
        version = self._publish()
        self.assertContains(self._dashboard(), POPUP)
        self.assertEqual(self._close(version).status_code, 200)
        self.assertNotContains(self._dashboard(), POPUP)
        self._publish(hours=48)  # only the expiry changed: stays closed
        self.assertNotContains(self._dashboard(), POPUP)
        self._publish(items=[{"text": "Another feature", "url": ""}])
        self.assertContains(self._dashboard(), POPUP)

    def test_closing_an_old_version_does_not_hide_a_newer_one(self):
        old = self._publish()
        self._publish(title="Newer")
        self._close(old)
        self.assertContains(self._dashboard(), POPUP)

    def test_seen_needs_login_and_post(self):
        self.assertEqual(
            self.client.get(reverse("agents:agent_whats_new_seen")).status_code, 405
        )
        self.client.logout()
        self.assertEqual(self._close("x").status_code, 401)

    def test_unsafe_links_are_dropped(self):
        items = whats_new.parse_items(
            "A | javascript:alert(1)\nB | //evil.example\nC | https://ok.example/x\nD | /agent/"
        )
        self.assertEqual(
            [i["url"] for i in items], ["", "", "https://ok.example/x", "/agent/"]
        )
