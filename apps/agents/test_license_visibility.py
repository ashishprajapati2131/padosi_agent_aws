"""Agents can hide their IRDAI license number from their public card and profile."""

import json

from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase

from apps.agents.models import Agent, AgentProfile


class LicenseNumberVisibilityTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("lic", "lic@example.com", "x")
        self.agent = Agent.objects.create(
            fullname="Lic Agent",
            email="lic@example.com",
            mobile="9000000555",
            status="active",
        )
        self.profile = AgentProfile.objects.create(
            agent=self.agent, license_number="IRDA-123456"
        )

    def toggle(self, value):
        from apps.agents.views.dashboard import agent_update_visibility

        request = RequestFactory().post(
            "/agent/update-visibility/",
            data=json.dumps({"field": "show_license_number", "value": value}),
            content_type="application/json",
        )
        request.user = self.user
        return json.loads(agent_update_visibility(request).content)

    def card(self):
        self.profile.refresh_from_db()
        return render_to_string(
            "partials/agent-card-license.html", {"profile": self.profile}
        )

    def test_shown_by_default(self):
        self.assertTrue(self.profile.show_license_number)
        self.assertIn("IRDA-123456", self.card())

    def test_agent_switches_it_off_and_on_from_the_dashboard(self):
        self.assertTrue(self.toggle(0)["success"])
        html = self.card()
        self.assertNotIn("IRDA-123456", html)  # not in the text nor the tooltip
        self.assertIn("Licensed", html)  # the IRDAI badge stays

        self.assertTrue(self.toggle(1)["success"])
        self.assertIn("IRDA-123456", self.card())
