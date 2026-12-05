"""AI Command Center: the page, its data, settings and stopping a lead.

The Artha client is always mocked. The Artha customer must always be the logged-in agent's own.
"""

import datetime
import json
from unittest.mock import Mock, patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.agents.models import ArthaAgentHire, ArthaCustomerLink
from apps.agents.services.artha_client import ArthaError, new_hire_key
from apps.agents.services.artha_keys import agent_key, seal, unseal
from apps.agents.test_ai_agents import _make_agent
from apps.agents.views.ai_pipeline import clean_settings

CLIENT = "apps.agents.services.artha_client"
PAID = "apps.agents.middleware.agent_can_access_dashboard"
CUSTOMER = "11111111-1111-1111-1111-111111111111"
OTHER_CUSTOMER = "22222222-2222-2222-2222-222222222222"
LEAD = "33333333-3333-3333-3333-333333333333"
HIRE_ID = "44444444-4444-4444-4444-444444444444"
PIPELINE = {"autopilot": True, "leads": [], "totalLeads": 0, "agents": []}


@override_settings(ALLOWED_HOSTS=["testserver", "localhost"])
class _Base(TestCase):
    # Running hires made for the logged-in agent: the whole team unless a test class says otherwise.
    hired = ("team",)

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
        for agent_id in self.hired:
            self.hire(agent_id)

    def hire(self, agent_id="sales", key="", **kw):
        return ArthaAgentHire.objects.create(
            agent=self.agent,
            artha_agent_id=agent_id,
            artha_hire_id=kw.pop("artha_hire_id", "44444444-4444-4444-4444-444444444444"),
            days=30,
            source="admin",
            request_id=kw.pop("request_id", f"r-{agent_id}"),
            status=kw.pop("status", "active"),
            ends_at=kw.pop("ends_at", datetime.datetime.now() + datetime.timedelta(days=5)),
            api_key_enc=seal(key) if key else "",
            **kw,
        )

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

    def test_passes_arthas_search_options_cleaned(self):
        with patch(f"{CLIENT}.search_pipeline_now", return_value={"running": True}) as search:
            self.post(
                "ai_pipeline_search",
                {"query": "agent", "source": "google", "radiusKm": "500", "cellKm": "x", "grid": True,
                 "expand": "yes", "areas": " Vesu, 395007 ,,Vesu"},
            )
            self.post("ai_pipeline_search", {"query": "agent", "source": "everything", "areas": ["Adajan", 7]})
        self.assertEqual(
            search.call_args_list[0].args[1],
            {"query": "agent", "source": "google", "radiusKm": 100, "grid": True, "areas": ["Vesu", "395007"]},
        )
        self.assertEqual(search.call_args_list[1].args[1], {"query": "agent", "areas": ["Adajan"]})

    def test_passes_on_arthas_reason(self):
        error = ArthaError("A search is already running", status=400)
        with patch(f"{CLIENT}.search_pipeline_now", side_effect=error):
            res = self.post("ai_pipeline_search", {})
        self.assertEqual(res.json()["message"], "A search is already running")


class ArthaFailureTests(_Base):
    def test_shows_arthas_reason_for_every_refusal(self):
        for status, code in ((404, 400), (409, 400), (422, 400), (429, 429)):
            with patch(f"{CLIENT}.search_pipeline_now", side_effect=ArthaError("A search is already running", status=status)):
                res = self.post("ai_pipeline_search", {})
            self.assertEqual((res.status_code, res.json()["message"]), (code, "A search is already running"))

    def test_hides_outages_and_a_refused_partner_key(self):
        for status in (None, 401, 500, 503):
            with patch(f"{CLIENT}.search_pipeline_now", side_effect=ArthaError("Invalid API key", status=status)):
                res = self.post("ai_pipeline_search", {})
            self.assertEqual(res.status_code, 502)
            self.assertNotIn("API key", res.json()["message"])


class _ArjunBase(_Base):
    hired = ()


class AgentKeyTests(_ArjunBase):
    def test_key_round_trips_and_a_broken_one_reads_as_empty(self):
        self.assertEqual(unseal(seal("owa_k1_abc")), "owa_k1_abc")
        self.assertEqual(unseal("not-a-token"), "")

    def test_uses_the_stored_key_of_a_running_hire(self):
        self.hire(key="stored")
        with patch(f"{CLIENT}.new_hire_key") as fresh:
            self.assertEqual(agent_key(self.agent, ("sales", "team")), "stored")
        fresh.assert_not_called()

    def test_an_older_hire_gets_a_fresh_key_once(self):
        hire = self.hire()
        with patch(f"{CLIENT}.new_hire_key", return_value={"apiKey": "fresh"}) as fresh:
            self.assertEqual(agent_key(self.agent, ("sales",)), "fresh")
            self.assertEqual(agent_key(self.agent, ("sales",)), "fresh")
        fresh.assert_called_once_with(hire.artha_hire_id)

    def test_a_fresh_key_is_asked_for_on_the_partner_route(self):
        reply = Mock(status_code=201, json=Mock(return_value={"apiKey": "fresh"}))
        config = {"base_url": "https://artha.test/api", "partner_key": "partner"}
        with patch(f"{CLIENT}.get_config", return_value=config), patch(f"{CLIENT}._http.request", return_value=reply) as call:
            self.assertEqual(new_hire_key(HIRE_ID), {"apiKey": "fresh"})
        self.assertEqual(call.call_args[0][:2], ("POST", f"https://artha.test/api/ai-workforce/partner/hires/{HIRE_ID}/key"))

    def test_no_key_without_a_running_hire_of_that_agent(self):
        self.hire(agent_id="social", key="x")
        self.hire(key="y", request_id="old", ends_at=datetime.datetime.now() - datetime.timedelta(days=1))
        with patch(f"{CLIENT}.new_hire_key") as fresh:
            self.assertIsNone(agent_key(self.agent, ("sales", "team")))
        fresh.assert_not_called()


class ArjunDeskTests(_ArjunBase):
    def test_reads_only_listed_parts_with_arjuns_own_key(self):
        self.hire(agent_id="team", key="team-key")
        with patch(f"{CLIENT}.agent_call", return_value=[{"id": "x"}]) as call:
            res = self.client.get(reverse("agents:desk_data", args=["sales", "outbox"]), {"status": "pending_review"})
            bad = self.client.get(reverse("agents:desk_data", args=["sales", "config"]))
        self.assertEqual(res.json(), {"success": True, "data": [{"id": "x"}]})
        call.assert_called_once_with("team-key", "GET", "sales-agent/outbox", params={"status": "pending_review"}, json=None)
        self.assertEqual(bad.status_code, 404)

    def test_lists_every_business_found_without_its_signals(self):
        self.hire(key="k")
        found = [{"id": "c1", "name": "Shah Insurance", "phone": "+9198", "signals": [{"x": 1}], "domain": "s.in"}]
        with patch(f"{CLIENT}.agent_call", return_value=found) as call:
            res = self.client.get(reverse("agents:desk_data", args=["sales", "companies"]))
        call.assert_called_once_with("k", "GET", "sales-agent/companies", params=None, json=None)
        self.assertEqual(res.json()["data"], [{"id": "c1", "name": "Shah Insurance", "phone": "+9198"}])

    def test_picks_a_whatsapp_template_and_replies_in_a_chat(self):
        self.hire(agent_id="team", key="k")
        with patch(f"{CLIENT}.agent_call", return_value={"ok": True}) as call:
            self.client.post(
                reverse("agents:desk_action", args=["sales", "pick_template"]),
                {"name": "insurance_intro", "language": "en", "params": ["{{name}}", 7, "x" * 300], "extra": 1},
                content_type="application/json",
            )
            self.client.post(
                reverse("agents:desk_action", args=["sales", "reply"]),
                {"id": "3f2b8c1e-1d2a-4b3c-9d8e-7f6a5b4c3d2e", "text": " Hi Ravi "},
                content_type="application/json",
            )
        first, second = call.call_args_list
        self.assertEqual(first.args, ("k", "PUT", "sales-agent/whatsapp/template"))
        self.assertEqual(first.kwargs["json"], {"name": "insurance_intro", "language": "en", "params": ["{{name}}", "x" * 200]})
        self.assertEqual(second.args, ("k", "POST", "sales-agent/conversations/3f2b8c1e-1d2a-4b3c-9d8e-7f6a5b4c3d2e/reply"))
        self.assertEqual(second.kwargs["json"], {"text": "Hi Ravi"})

    def test_sends_to_chosen_leads_and_imports_a_list(self):
        self.hire(agent_id="team", key="k")
        lead = "3f2b8c1e-1d2a-4b3c-9d8e-7f6a5b4c3d2e"
        with patch(f"{CLIENT}.agent_call", return_value={"sent": 1, "failed": []}) as call:
            self.client.post(
                reverse("agents:desk_action", args=["sales", "send_now"]),
                {"ids": [lead, "not-an-id", 5] + [lead] * 20, "text": " Hello "},
                content_type="application/json",
            )
            self.client.post(
                reverse("agents:desk_action", args=["sales", "import"]),
                {"prospects": [{"phone": "+91 98000 00001", "name": "Asha"}, {"phone": "abc"}]},
                content_type="application/json",
            )
        first, second = call.call_args_list
        self.assertEqual(first.args, ("k", "POST", "sales-agent/whatsapp/send"))
        self.assertEqual(first.kwargs["json"], {"ids": [lead] * 8, "text": "Hello"})
        self.assertEqual(second.args, ("k", "POST", "sales-agent/prospects"))
        self.assertEqual(second.kwargs["json"], {"prospects": [{"phone": "+91 98000 00001", "name": "Asha"}]})

    def test_starting_picked_businesses_sends_only_valid_ids(self):
        self.hire(agent_id="sales", key="k")
        lead = "3f2b8c1e-1d2a-4b3c-9d8e-7f6a5b4c3d2e"
        with patch(f"{CLIENT}.agent_call", return_value={"started": 1}) as call:
            res = self.client.post(
                reverse("agents:desk_action", args=["sales", "start"]),
                {"ids": [lead, "not-an-id"]},
                content_type="application/json",
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(call.call_args.args, ("k", "POST", "sales-agent/prospects/start"))
        self.assertEqual(call.call_args.kwargs["json"], {"ids": [lead]})

    def test_without_arjun_hired_says_so(self):
        self.hire(agent_id="social", key="x")
        with patch(f"{CLIENT}.agent_call") as call:
            res = self.client.get(reverse("agents:desk_data", args=["sales", "overview"]))
        self.assertEqual(res.json()["message"], "Add Arjun to your team first.")
        call.assert_not_called()

    def test_a_rejected_key_is_replaced_once(self):
        self.hire(key="old")
        with (
            patch(f"{CLIENT}.agent_call", side_effect=[ArthaError("bad key", status=401), {"ok": True}]) as call,
            patch(f"{CLIENT}.new_hire_key", return_value={"apiKey": "new"}),
        ):
            res = self.client.get(reverse("agents:desk_data", args=["sales", "overview"]))
        self.assertEqual(res.json()["data"], {"ok": True})
        self.assertEqual(call.call_args.args[0], "new")

    def test_actions_send_only_cleaned_bodies_to_fixed_routes(self):
        self.hire(key="k")
        lead = LEAD
        with patch(f"{CLIENT}.agent_call", return_value={}) as call:
            ok = [
                self.client.post(reverse("agents:desk_action", args=["sales", a]), json.dumps(b), content_type="application/json").status_code
                for a, b in (
                    ("edit", {"id": lead.upper(), "body": " Hi ", "subject": "", "status": "sent"}),
                    ("conversation", {"id": lead, "status": "needs_human"}),
                    ("add", {"phone": " 919800000000 ", "name": "Asha", "tags": ["x"]}),
                    ("approve", {"id": lead}),
                )
            ]
        self.assertEqual(ok, [200, 200, 200, 200])
        self.assertEqual(
            [c.args[1:] + (c.kwargs["json"],) for c in call.call_args_list],
            [
                ("PUT", f"sales-agent/outbox/{lead}", {"body": "Hi"}),
                ("PUT", f"sales-agent/conversations/{lead}/status", {"status": "needs_human"}),
                ("POST", "sales-agent/prospects", {"prospects": [{"name": "Asha", "phone": "919800000000"}]}),
                ("POST", f"sales-agent/outbox/{lead}/approve", None),
            ],
        )

    def test_refuses_bad_ids_unknown_actions_and_empty_leads(self):
        self.hire(key="k")
        with patch(f"{CLIENT}.agent_call") as call:
            codes = [
                self.client.post(reverse("agents:desk_action", args=["sales", a]), json.dumps(b), content_type="application/json").status_code
                for a, b in (
                    ("approve", {"id": "../../config"}),
                    ("delete-everything", {"id": LEAD}),
                    ("conversation", {"id": LEAD, "status": "deleted"}),
                    ("add", {"name": "No contact"}),
                    ("edit", {"id": LEAD, "body": "   "}),
                )
            ]
        self.assertEqual(codes, [404, 400, 400, 400, 400])
        call.assert_not_called()


class OtherDeskTests(_ArjunBase):
    def desk_post(self, desk, action, body):
        return self.client.post(
            reverse("agents:desk_action", args=[desk, action]), json.dumps(body), content_type="application/json"
        )

    def test_calls_pass_on_only_safe_fields(self):
        self.hire(agent_id="calling", key="vaani", request_id="v")
        answer = {"items": [{"id": LEAD, "phone": "+919800000001", "status": "failed", "error": "Twilio 21219 raw", "twilioCallSid": "CA1"}], "total": 1}
        with patch(f"{CLIENT}.agent_call", return_value=answer) as call:
            res = self.client.get(reverse("agents:desk_data", args=["calling", "calls"]), {"status": "failed", "limit": 9999})
        self.assertEqual(res.json()["data"], {"items": [{"id": LEAD, "phone": "+919800000001", "status": "failed"}], "total": 1})
        self.assertEqual(call.call_args.kwargs["params"], {"limit": 100, "status": "failed"})

    def test_setup_shows_only_whether_calls_can_go_out(self):
        self.hire(agent_id="calling", key="vaani", request_id="v")
        with patch(f"{CLIENT}.agent_call", return_value={"readyForPhoneCalls": False, "twilioError": "raw", "serverPort": 2785}):
            res = self.client.get(reverse("agents:desk_data", args=["calling", "setup"]))
        self.assertEqual(res.json()["data"], {"readyForPhoneCalls": False})

    def test_a_call_list_keeps_only_valid_numbers(self):
        self.hire(agent_id="calling", key="vaani", request_id="v")
        rows = [{"phone": "+91 98000 00001", "name": " Asha "}, {"phone": "call me"}, "x", {"phone": "+919800000002", "extra": 1}]
        with patch(f"{CLIENT}.agent_call", return_value={"queued": 2}) as call:
            ok = self.desk_post("calling", "batch", {"name": "Diwali list", "contacts": rows})
            empty = self.desk_post("calling", "batch", {"name": "Empty", "contacts": [{"phone": "no"}]})
        self.assertEqual(ok.json()["data"], {"queued": 2})
        self.assertEqual(
            call.call_args.kwargs["json"]["contacts"],
            [{"phone": "+91 98000 00001", "name": "Asha"}, {"phone": "+919800000002"}],
        )
        self.assertEqual(empty.status_code, 400)

    def test_reads_are_kept_until_a_change_but_live_status_never(self):
        self.hire(agent_id="team", key="team", request_id="t")
        deals = reverse("agents:desk_data", args=["crm", "deals"])
        with patch(f"{CLIENT}.agent_call", return_value=[]) as call:
            self.client.get(deals)
            self.client.get(deals)
            self.assertEqual(call.call_count, 1)
            self.desk_post("crm", "move", {"id": LEAD, "stage": "won"})
            self.client.get(deals)
            self.assertEqual(call.call_count, 3)
            status = reverse("agents:desk_data", args=["sales", "status"])
            self.client.get(status)
            self.client.get(status)
            self.assertEqual(call.call_count, 5)

    def test_reminder_done_sends_a_fixed_body_and_posts_need_https_media(self):
        self.hire(agent_id="team", key="team", request_id="t")
        with patch(f"{CLIENT}.agent_call", return_value={}) as call:
            self.desk_post("crm", "done", {"id": LEAD, "status": "open", "title": "x"})
            self.desk_post("social", "post", {"platform": "instagram", "caption": "Hi", "mediaUrl": "javascript:alert(1)"})
        self.assertEqual(call.call_args_list[0].kwargs["json"], {"status": "done"})
        self.assertEqual(call.call_args_list[1].kwargs["json"], {"platform": "instagram", "caption": "Hi"})

    def test_reply_needs_a_clean_thread_id(self):
        self.hire(agent_id="social", key="meera", request_id="m")
        with patch(f"{CLIENT}.agent_call", return_value={"id": "m1", "raw": "x"}) as call:
            bad = self.desk_post("social", "reply", {"id": LEAD, "thread": "../../accounts", "text": "Hi"})
            good = self.desk_post("social", "reply", {"id": LEAD, "thread": "t_123", "text": "Hi"})
        self.assertEqual(bad.status_code, 404)
        self.assertEqual(good.json()["data"], {"id": "m1"})
        self.assertEqual(call.call_args.args[1:3], ("POST", f"social-automation/inbox/{LEAD}/t_123"))

    def test_each_desk_needs_its_own_hire(self):
        self.hire(key="arjun")
        with patch(f"{CLIENT}.agent_call") as call:
            res = self.client.get(reverse("agents:desk_data", args=["crm", "deals"]))
        self.assertEqual(res.json()["message"], "Add Smriti to your team first.")
        call.assert_not_called()


class CleanSettingsTests(TestCase):
    def test_keeps_zero_and_clamps_the_rest(self):
        self.assertEqual(
            clean_settings({"callAfterHours": 0, "emailAfterDays": -3, "maxFollowUps": 50, "enabled": False}),
            {"enabled": False, "callAfterHours": 0, "emailAfterDays": 0, "maxFollowUps": 10},
        )

    def test_drops_wrong_types(self):
        self.assertEqual(clean_settings({"enabled": 1, "leadsPerDay": True, "locations": "Surat", "followUpDays": []}), {})


class OnlyHiredAgentsTests(_Base):
    """An agent sees and runs only the AI agents it hired; the server refuses the rest."""

    hired = ("calling",)
    ALL = [{"id": i, "hired": True} for i in ("sales", "whatsapp", "email", "calling", "social", "crm")]

    def test_page_shows_only_the_hired_agents(self):
        res = self.client.get(reverse("agents:ai_command_center"))
        self.assertEqual([t["id"] for t in res.context["team"]], ["calling"])

    def test_without_any_hire_the_page_offers_the_whole_team(self):
        ArthaAgentHire.objects.update(status="expired")
        res = self.client.get(reverse("agents:ai_command_center"))
        self.assertEqual(len(res.context["team"]), 6)
        with patch(f"{CLIENT}.get_pipeline", return_value={**PIPELINE, "agents": self.ALL}):
            data = self.client.get(reverse("agents:ai_pipeline_data"))
        self.assertEqual(data.json(), {"success": True, "linked": False})

    def test_data_holds_only_the_hired_agents(self):
        with patch(f"{CLIENT}.get_pipeline", return_value={**PIPELINE, "agents": self.ALL}):
            res = self.client.get(reverse("agents:ai_pipeline_data"))
        self.assertEqual([a["id"] for a in res.json()["pipeline"]["agents"]], ["calling"])

    def test_arjun_hire_brings_email_with_it(self):
        self.hire("sales")
        res = self.client.get(reverse("agents:ai_command_center"))
        self.assertEqual({t["id"] for t in res.context["team"]}, {"sales", "calling", "email"})

    def test_refuses_to_run_an_agent_not_hired(self):
        with patch(f"{CLIENT}.search_pipeline_now") as search, patch(f"{CLIENT}.update_pipeline") as settings,                 patch(f"{CLIENT}.stop_pipeline_lead") as stop, patch(f"{CLIENT}.switch_pipeline_agent") as switch:
            for name, body in (
                ("ai_pipeline_search", {"query": "gym"}),
                ("ai_pipeline_settings", {"enabled": True}),
                ("ai_pipeline_stop", {"lead": LEAD}),
                ("ai_pipeline_agent", {"agent": "sales", "on": True}),
                ("ai_pipeline_agent", {"agent": "crm", "on": False}),
            ):
                res = self.post(name, body)
                self.assertEqual(res.status_code, 403, name)
                self.assertIn("to your team first", res.json()["message"])
            self.assertEqual(self.post("ai_pipeline_agent", {"agent": "calling", "on": False}).json(), {"success": True})
        for refused in (search, settings, stop):
            refused.assert_not_called()
        switch.assert_called_once_with(CUSTOMER, "calling", False)
