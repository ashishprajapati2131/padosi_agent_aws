"""Mobile API for AI agents (/api/v1/agents/ai/*): the website's views, run for the agent of the login token.

The Artha client is always mocked. The agent must come from the token, never from the request.
"""

import datetime
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import TransactionTestCase, override_settings
from fastapi.testclient import TestClient

from apps.agents.models import ArthaAgentHire, ArthaCustomerLink
from apps.agents.test_ai_agents import _make_agent
from fastapi_app.dependencies.auth import get_current_agent
from fastapi_app.main import app

CLIENT = "apps.agents.services.artha_client"
CUSTOMER = "11111111-1111-1111-1111-111111111111"
OTHER_CUSTOMER = "22222222-2222-2222-2222-222222222222"
LEAD = "33333333-3333-3333-3333-333333333333"
PIPELINE = {
    "autopilot": True,
    "leads": [],
    "totalLeads": 0,
    "agents": [{"id": "sales", "state": "working"}, {"id": "calling", "state": "idle"}],
}
BASE = "/v1/agents/ai"


# TransactionTestCase: the route runs in a worker thread, which must see the rows this test saved.
@override_settings(ALLOWED_HOSTS=["testserver"])
class MobileAiAgentsApiTests(TransactionTestCase):
    def setUp(self):
        cache.clear()
        _user, self.agent = _make_agent()
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id=CUSTOMER)
        _other_user, self.other = _make_agent("other@example.com", "9000000222")
        ArthaCustomerLink.objects.create(agent=self.other, artha_customer_id=OTHER_CUSTOMER)
        self.hire("sales")
        patcher = patch(f"{CLIENT}.is_configured", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.login(self.agent)
        self.addCleanup(app.dependency_overrides.clear)
        self.api = TestClient(app)

    def login(self, agent):
        app.dependency_overrides[get_current_agent] = lambda: SimpleNamespace(id=agent.pk)

    def hire(self, agent_id):
        return ArthaAgentHire.objects.create(
            agent=self.agent,
            artha_agent_id=agent_id,
            artha_hire_id="44444444-4444-4444-4444-444444444444",
            days=30,
            source="admin",
            request_id=f"r-{agent_id}",
            status="active",
            ends_at=datetime.datetime.now() + datetime.timedelta(days=5),
        )

    def test_needs_a_login_token(self):
        app.dependency_overrides.clear()
        for method, path in (("get", "/pipeline"), ("get", "/catalog"), ("post", "/pipeline/settings")):
            self.assertIn(getattr(self.api, method)(BASE + path).status_code, (401, 403), path)

    def test_pipeline_is_read_for_the_token_agent_and_shows_only_hired_agents(self):
        with patch(f"{CLIENT}.get_pipeline", return_value=PIPELINE) as get_pipeline:
            res = self.api.get(f"{BASE}/pipeline")
        self.assertEqual(res.status_code, 200)
        get_pipeline.assert_called_once_with(CUSTOMER)
        self.assertEqual([a["id"] for a in res.json()["pipeline"]["agents"]], ["sales"])

    def test_another_agent_gets_its_own_customer(self):
        self.login(self.other)
        ArthaAgentHire.objects.filter(agent=self.agent).update(agent=self.other)
        with patch(f"{CLIENT}.get_pipeline", return_value=PIPELINE) as get_pipeline:
            self.api.get(f"{BASE}/pipeline")
        get_pipeline.assert_called_once_with(OTHER_CUSTOMER)

    def test_settings_are_cleaned_like_on_the_website(self):
        with patch(f"{CLIENT}.update_pipeline", return_value={"enabled": True}) as update:
            res = self.api.post(
                f"{BASE}/pipeline/settings",
                json={"enabled": True, "leadsPerDay": 9999, "customerId": OTHER_CUSTOMER},
            )
        self.assertEqual(res.status_code, 200)
        update.assert_called_once_with(CUSTOMER, {"enabled": True, "leadsPerDay": 500})

    def test_an_agent_that_is_not_hired_cannot_be_switched(self):
        with patch(f"{CLIENT}.switch_pipeline_agent") as switch:
            res = self.api.post(f"{BASE}/pipeline/agent", json={"agent": "calling", "on": False})
        self.assertEqual(res.status_code, 403)
        switch.assert_not_called()

    def test_stop_rejects_a_bad_lead_id(self):
        with patch(f"{CLIENT}.stop_pipeline_lead") as stop:
            self.assertEqual(self.api.post(f"{BASE}/pipeline/stop", json={"lead": "1 OR 1=1"}).status_code, 404)
            stop.assert_not_called()
            self.assertEqual(self.api.post(f"{BASE}/pipeline/stop", json={"lead": LEAD}).status_code, 200)
        stop.assert_called_once_with(CUSTOMER, LEAD)

    def test_desk_refuses_unknown_names_and_actions(self):
        self.assertEqual(self.api.get(f"{BASE}/desk/nope/overview").status_code, 404)
        self.assertEqual(self.api.post(f"{BASE}/desk/sales/do/nope", json={}).status_code, 400)
        self.assertEqual(self.api.get(f"{BASE}/desk/sa%2Fles/overview").status_code, 404)

    def test_desks_lists_only_hired_desks_with_what_they_accept(self):
        desks = self.api.get(f"{BASE}/desks").json()["desks"]
        self.assertEqual(sorted(desks), ["email", "sales"])
        self.assertIn("overview", desks["sales"]["parts"])
        self.assertEqual(desks["sales"]["parts"]["outbox"]["filters"], ["status"])
        self.assertEqual(desks["sales"]["actions"]["approve"]["needs"], ["id"])
        self.assertEqual(desks["sales"]["actions"]["add"]["one_of"], ["phone", "email"])
        self.assertNotIn("sales-agent", str(desks))

    def test_a_body_that_is_not_an_object_or_is_too_large_is_refused(self):
        with patch(f"{CLIENT}.update_pipeline") as update:
            res = self.api.post(f"{BASE}/pipeline/settings", content=b"[1,2]")
            self.assertEqual(res.status_code, 400)
            big = self.api.post(f"{BASE}/pipeline/settings", content=b" " * (300 * 1024))
            self.assertEqual(big.status_code, 413)
        update.assert_not_called()

    def test_team_lists_hired_agents_with_full_photo_urls(self):
        team = self.api.get(f"{BASE}/team").json()["team"]
        self.assertEqual([m["id"] for m in team], ["sales", "email"])
        self.assertTrue(all(m["hired"] for m in team))
        self.assertTrue(team[0]["photo"].startswith("http"))

    def test_catalog_lists_agents_and_this_agents_hire(self):
        with patch("apps.agents.services.ai_agents.self_hire_enabled", return_value=False):
            data = self.api.get(f"{BASE}/catalog").json()
        self.assertTrue(data["has_hires"])
        arjun = next(a for a in data["agents"] if a["key"] == "arjun")
        self.assertEqual(arjun["hire"]["status"], "active")
        self.assertEqual(arjun["agent"], "sales")
        self.assertIsNone(next(a for a in data["agents"] if a["key"] == "kriti")["hire"])

    def test_request_makes_a_ticket_for_the_token_agent(self):
        res = self.api.post(
            f"{BASE}/request",
            json={"agent": "Arjun", "name": "Ravi", "mobile": "9825000001"},
        )
        self.assertEqual(res.status_code, 200)
        from apps.admin_panel.models import ContactSubmission

        self.assertEqual(ContactSubmission.objects.get().agent_id, self.agent.pk)

    def test_nothing_is_paid_for_inside_the_app(self):
        for path in ("buy", "verify"):
            self.assertIn(self.api.post(f"{BASE}/{path}", json={"agent": "arjun"}).status_code, (404, 405))

    def test_hire_handoff_gives_a_one_time_website_link_for_the_token_agent(self):
        from apps.agents.test_plan_upgrade_handoff import _FakeDB
        from fastapi_app.database import get_db
        from plan_upgrade_handoff import AI_AGENTS_HANDOFF, hash_handoff_token

        db = _FakeDB()
        app.dependency_overrides[get_db] = lambda: db
        body = self.api.post(f"{BASE}/hire-handoff").json()
        token = body["url"].split("/agent/app-upgrade/?token=")[1]
        self.assertTrue(db.committed)
        self.assertEqual(db.added[0].agent_id, self.agent.pk)
        self.assertEqual(db.added[0].plan_slug, AI_AGENTS_HANDOFF)
        self.assertEqual(db.added[0].token_hash, hash_handoff_token(token))

    def test_hire_handoff_is_rate_limited(self):
        from apps.agents.test_plan_upgrade_handoff import _FakeDB
        from fastapi_app.database import get_db

        app.dependency_overrides[get_db] = lambda: _FakeDB(count=5)
        self.assertEqual(self.api.post(f"{BASE}/hire-handoff").status_code, 429)

    def test_report_makes_a_ticket_and_stops_a_flood(self):
        from apps.admin_panel.models import ContactSubmission
        from fastapi_app.routers.ai_agents import REPORTS_PER_HOUR

        self.assertEqual(self.api.post(f"{BASE}/report", json={"text": "  "}).status_code, 400)
        res = self.api.post(f"{BASE}/report", json={"text": "Rude reply", "agent": "whatsapp", "reason": "offensive"})
        self.assertEqual(res.status_code, 200)
        ticket = ContactSubmission.objects.get()
        self.assertEqual(res.json()["reference_id"], ticket.reference_id)
        self.assertEqual(ticket.agent_id, self.agent.pk)
        self.assertIn("Rude reply", ticket.message)
        for _ in range(REPORTS_PER_HOUR - 1):
            self.api.post(f"{BASE}/report", json={"text": "again"})
        self.assertEqual(self.api.post(f"{BASE}/report", json={"text": "again"}).status_code, 429)
        self.assertEqual(ContactSubmission.objects.count(), REPORTS_PER_HOUR)

    def test_whats_new_is_read_and_closed_for_the_token_agent(self):
        popup = {"title": "New", "version": "v7", "items": [{"text": "AI team", "url": "/agent/ai/"}, {"text": "Plain", "url": ""}]}
        with patch("apps.agents.services.whats_new.popup_for", return_value=popup) as popup_for:
            data = self.api.get("/v1/agents/whats-new").json()
        self.assertEqual(popup_for.call_args.args[0].pk, self.agent.pk)
        self.assertEqual(data["popup"]["version"], "v7")
        self.assertTrue(data["popup"]["items"][0]["url"].startswith("http"))
        self.assertEqual(data["popup"]["items"][1]["url"], "")
        with patch("apps.agents.services.whats_new.popup_for", return_value=None):
            self.assertIsNone(self.api.get("/v1/agents/whats-new").json()["popup"])
        self.assertEqual(self.api.post("/v1/agents/whats-new/seen", json={"version": "v7"}).status_code, 200)
        self.agent.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual(self.agent.whats_new_seen, "v7")
        self.assertNotEqual(self.other.whats_new_seen, "v7")

