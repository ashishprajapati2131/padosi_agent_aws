"""AI Command Center: the page, its data, settings and stopping a lead.

The Artha client is always mocked. The Artha customer must always be the logged-in agent's own.
"""

import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.agents.models import ArthaCustomerLink
from apps.agents.services.artha_client import ArthaError
from apps.agents.test_ai_agents import _make_agent
from apps.agents.views.ai_pipeline import clean_settings

CLIENT = "apps.agents.services.artha_client"
PAID = "apps.agents.middleware.agent_can_access_dashboard"
CUSTOMER = "11111111-1111-1111-1111-111111111111"
OTHER_CUSTOMER = "22222222-2222-2222-2222-222222222222"
LEAD = "33333333-3333-3333-3333-333333333333"
PIPELINE = {"autopilot": True, "leads": [], "totalLeads": 0}


@override_settings(ALLOWED_HOSTS=["testserver", "localhost"])
class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.agent = _make_agent()
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id=CUSTOMER)
        _other_user, other = _make_agent("other@example.com", "9000000222")
        ArthaCustomerLink.objects.create(agent=other, artha_customer_id=OTHER_CUSTOMER)
        self.client.force_login(self.user)
        for target, value in ((PAID, True), (f"{CLIENT}.is_configured", True)):
            patcher = patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def post(self, name, body):
        return self.client.post(reverse(f"agents:{name}"), json.dumps(body), content_type="application/json")


class PageTests(_Base):
    def test_page_needs_login(self):
        self.client.logout()
        res = self.client.get(reverse("agents:ai_command_center"))
        self.assertEqual(res.status_code, 302)
        self.assertIn("agent-login", res["Location"])

    def test_page_renders_for_an_agent(self):
        res = self.client.get(reverse("agents:ai_command_center"))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "AI Command Center")
        self.assertContains(res, reverse("agents:ai_pipeline_data"))
        self.assertContains(res, "img/logo-400")
        self.assertNotContains(res, "demo")

    def test_unpaid_agent_is_sent_to_the_plans(self):
        with patch(PAID, return_value=False):
            page = self.client.get(reverse("agents:ai_command_center"))
            data = self.client.get(reverse("agents:ai_pipeline_data"))
        self.assertEqual(page.status_code, 302)
        self.assertEqual(data.status_code, 403)
        self.assertFalse(data.json()["success"])


class DataTests(_Base):
    def test_reads_only_the_agents_own_customer_and_caches_it(self):
        with patch(f"{CLIENT}.get_pipeline", return_value=PIPELINE) as get:
            first = self.client.get(reverse("agents:ai_pipeline_data"), {"customer": OTHER_CUSTOMER})
            self.client.get(reverse("agents:ai_pipeline_data"))
        self.assertEqual(first.json(), {"success": True, "linked": True, "pipeline": PIPELINE})
        get.assert_called_once_with(CUSTOMER)

    def test_agent_without_a_team_gets_the_welcome_state(self):
        ArthaCustomerLink.objects.filter(agent=self.agent).delete()
        with patch(f"{CLIENT}.get_pipeline") as get:
            res = self.client.get(reverse("agents:ai_pipeline_data"))
        self.assertEqual(res.json(), {"success": True, "linked": False})
        get.assert_not_called()

    def test_artha_down_gives_a_plain_message(self):
        with patch(f"{CLIENT}.get_pipeline", side_effect=ArthaError("ECONNREFUSED 10.0.0.4")):
            res = self.client.get(reverse("agents:ai_pipeline_data"))
        self.assertEqual(res.status_code, 502)
        self.assertNotIn("ECONNREFUSED", res.json()["message"])


class SettingsTests(_Base):
    def test_sends_only_cleaned_settings_for_the_agents_own_customer(self):
        cache.set(f"artha:pipeline:{self.agent.pk}", PIPELINE, 60)
        with patch(f"{CLIENT}.update_pipeline", return_value={"enabled": True}) as update:
            res = self.post(
                "ai_pipeline_settings",
                {
                    "enabled": True,
                    "queries": [" dentist ", "dentist", "", 5],
                    "leadsPerDay": 99999,
                    "followUpDays": {"hot": "2", "warm": "x"},
                    "maxCallsPerDay": 500,
                    "lastRunAt": "hack",
                    "customer": OTHER_CUSTOMER,
                },
            )
        self.assertEqual(res.json(), {"success": True, "settings": {"enabled": True}})
        update.assert_called_once_with(
            CUSTOMER,
            {"enabled": True, "queries": ["dentist"], "leadsPerDay": 500, "followUpDays": {"hot": 2}},
        )
        self.assertIsNone(cache.get(f"artha:pipeline:{self.agent.pk}"))

    def test_passes_on_arthas_reason_for_a_refusal(self):
        error = ArthaError("Add at least one kind of business to look for", status=400)
        with patch(f"{CLIENT}.update_pipeline", side_effect=error):
            res = self.post("ai_pipeline_settings", {"enabled": True})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(res.json()["message"], "Add at least one kind of business to look for")

    def test_nothing_valid_to_save(self):
        with patch(f"{CLIENT}.update_pipeline") as update:
            res = self.post("ai_pipeline_settings", {"enabled": "yes", "queries": "dentist"})
        self.assertEqual(res.status_code, 400)
        update.assert_not_called()

    def test_get_is_not_allowed(self):
        self.assertEqual(self.client.get(reverse("agents:ai_pipeline_settings")).status_code, 405)


class StopLeadTests(_Base):
    def test_stops_a_lead_of_the_agents_own_customer(self):
        with patch(f"{CLIENT}.stop_pipeline_lead", return_value={"stopped": True}) as stop:
            res = self.post("ai_pipeline_stop", {"lead": LEAD.upper(), "customer": OTHER_CUSTOMER})
        self.assertEqual(res.json(), {"success": True})
        stop.assert_called_once_with(CUSTOMER, LEAD)

    def test_rejects_anything_that_is_not_a_lead_id(self):
        with patch(f"{CLIENT}.stop_pipeline_lead") as stop:
            for lead in ("", "../hires/x/stop", f"{LEAD}/../../x", 7):
                self.assertEqual(self.post("ai_pipeline_stop", {"lead": lead}).status_code, 404)
        stop.assert_not_called()

    def test_too_many_changes_are_refused(self):
        with patch(f"{CLIENT}.stop_pipeline_lead", return_value={"stopped": True}) as stop:
            codes = [self.post("ai_pipeline_stop", {"lead": LEAD}).status_code for _ in range(22)]
        self.assertEqual(codes[:20], [200] * 20)
        self.assertEqual(codes[20:], [429, 429])
        self.assertEqual(stop.call_count, 20)

    def test_unknown_lead_is_a_404(self):
        with patch(f"{CLIENT}.stop_pipeline_lead", side_effect=ArthaError("Lead not found", status=404)):
            self.assertEqual(self.post("ai_pipeline_stop", {"lead": LEAD}).status_code, 404)


class AgentSwitchTests(_Base):
    def test_switches_one_agent_of_the_agents_own_customer(self):
        cache.set(f"artha:pipeline:{self.agent.pk}", PIPELINE, 60)
        with patch(f"{CLIENT}.switch_pipeline_agent", return_value={"on": False}) as switch:
            res = self.post("ai_pipeline_agent", {"agent": "calling", "on": False, "customer": OTHER_CUSTOMER})
        self.assertEqual(res.json(), {"success": True})
        switch.assert_called_once_with(CUSTOMER, "calling", False)
        self.assertIsNone(cache.get(f"artha:pipeline:{self.agent.pk}"))

    def test_rejects_unknown_agents_and_non_boolean_switches(self):
        with patch(f"{CLIENT}.switch_pipeline_agent") as switch:
            for body in ({"agent": "social", "on": True}, {"agent": "../hires", "on": True}, {"agent": "sales", "on": "no"}):
                self.assertEqual(self.post("ai_pipeline_agent", body).status_code, 400)
        switch.assert_not_called()

    def test_agent_without_a_team_cannot_switch(self):
        ArthaCustomerLink.objects.filter(agent=self.agent).delete()
        with patch(f"{CLIENT}.switch_pipeline_agent") as switch:
            self.assertEqual(self.post("ai_pipeline_agent", {"agent": "sales", "on": True}).status_code, 400)
        switch.assert_not_called()


class SearchNowTests(_Base):
    def test_starts_a_cleaned_search_for_the_agents_own_customer(self):
        with patch(f"{CLIENT}.search_pipeline_now", return_value={"running": True}) as search:
            res = self.post("ai_pipeline_search", {"query": "  gym ", "location": "", "limit": 9999, "customer": OTHER_CUSTOMER})
        self.assertEqual(res.json(), {"success": True})
        search.assert_called_once_with(CUSTOMER, {"query": "gym"})

    def test_passes_on_arthas_reason(self):
        error = ArthaError("A search is already running", status=400)
        with patch(f"{CLIENT}.search_pipeline_now", side_effect=error):
            res = self.post("ai_pipeline_search", {})
        self.assertEqual(res.json()["message"], "A search is already running")


class CleanSettingsTests(TestCase):
    def test_keeps_zero_and_clamps_the_rest(self):
        self.assertEqual(
            clean_settings({"callAfterHours": 0, "emailAfterDays": -3, "maxFollowUps": 50, "enabled": False}),
            {"enabled": False, "callAfterHours": 0, "emailAfterDays": 0, "maxFollowUps": 10},
        )

    def test_drops_wrong_types(self):
        self.assertEqual(clean_settings({"enabled": 1, "leadsPerDay": True, "locations": "Surat", "followUpDays": []}), {})
