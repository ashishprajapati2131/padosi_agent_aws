"""Admin → AI Agents: assign (any flag), RBAC, hire page and Arjun setup (Artha client mocked)."""

import datetime
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase

from apps.admin_panel.models import AdminActivityLog
from apps.admin_panel.models.admin_auth import Admin
from apps.admin_panel.models.user_session import UserSession, UserSessionData
from apps.agents.models import Agent, ArthaAgentHire, ArthaCustomerLink
from apps.home.models import SiteSetting

CLIENT = "apps.agents.services.artha_client"


class AiAgentsAdminTests(TestCase):
    def setUp(self):
        cache.clear()
        self.super = Admin.objects.create(
            name="Super", email="super_ai@test.com", password="x", role="super"
        )
        self.sales = Admin.objects.create(
            name="Sales",
            email="sales_ai@test.com",
            password="x",
            role="admin",
            permissions=["ai_agents"],
        )
        self.other = Admin.objects.create(
            name="Other",
            email="other_ai@test.com",
            password="x",
            role="admin",
            permissions=["broadcast"],
        )
        user = User.objects.create_user("agent_ai@test.com", "agent_ai@test.com", "x")
        self.agent = Agent.objects.create(
            user=user,
            fullname="Ravi Advisor",
            email="agent_ai@test.com",
            mobile="9825000001",
            status="active",
        )

    def _login(self, admin):
        now = datetime.datetime.now()
        token = f"tok_ai_{admin.id}_{UserSession.objects.count()}"
        sess = UserSession.objects.create(
            session_token=token,
            admin_id=admin.id,
            expires_at=now + datetime.timedelta(days=1),
            created_at=now,
            updated_at=now,
        )
        UserSessionData.objects.create(
            session=sess, data_key="admin_id", data_value=str(admin.id)
        )
        self.client.cookies["session_token"] = token

    @patch("apps.agents.services.ai_agents._start")
    def test_assign_works_with_flag_off_and_is_logged(self, start):
        SiteSetting.set_value("ai_agents_self_hire", "0", "general")
        self._login(self.sales)
        with self.captureOnCommitCallbacks(execute=True):
            resp = self.client.post(
                "/admin/ai-agents/assign/",
                {"agent_id": self.agent.pk, "artha_agent_id": "sales", "days": "90"},
            )
        self.assertEqual(resp.status_code, 302)
        hire = ArthaAgentHire.objects.get()
        self.assertEqual(
            (
                hire.agent,
                hire.artha_agent_id,
                hire.days,
                hire.source,
                hire.assigned_by_admin_id,
            ),
            (self.agent, "sales", 90, "admin", self.sales.id),
        )
        start.assert_called_once_with(hire.pk)
        self.assertTrue(
            AdminActivityLog.objects.filter(action="Admin assigned AI agent").exists()
        )

    def test_assign_rejects_unknown_agent_or_days(self):
        self._login(self.super)
        self.client.post(
            "/admin/ai-agents/assign/",
            {"agent_id": self.agent.pk, "artha_agent_id": "hacker", "days": "30"},
        )
        self.client.post(
            "/admin/ai-agents/assign/",
            {"agent_id": self.agent.pk, "artha_agent_id": "sales", "days": "0"},
        )
        self.assertFalse(ArthaAgentHire.objects.exists())

    def test_staff_without_permission_is_kept_out(self):
        self._login(self.other)
        resp = self.client.post(
            "/admin/ai-agents/assign/",
            {"agent_id": self.agent.pk, "artha_agent_id": "sales", "days": "30"},
        )
        self.assertNotEqual(resp.status_code, 200)
        self.assertFalse(ArthaAgentHire.objects.exists())

    @patch.dict("os.environ", {"ARTHA_PARTNER_KEY": "pk_test"})
    def test_index_and_hire_page_render(self):
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id="cust-1")
        hire = ArthaAgentHire.objects.create(
            agent=self.agent,
            artha_agent_id="sales",
            days=30,
            source="admin",
            request_id="admin-x",
            status="active",
            artha_hire_id="h-1",
            limits={"dailyLeads": 50},
        )
        self._login(self.sales)
        me = {
            "isActive": True,
            "walletBalance": 5000,
            "customerCount": 1,
            "maxCustomers": 100,
            "billingEnabled": True,
        }
        with patch(f"{CLIENT}.me", return_value=me):
            resp = self.client.get("/admin/ai-agents/?status=active")
        self.assertContains(resp, "Ravi Advisor")
        self.assertContains(resp, "₹5000")
        with (
            patch(f"{CLIENT}.hire_usage", return_value={"leadsToday": 12}),
            patch(
                f"{CLIENT}.whatsapp_status",
                return_value={"status": "SCAN_QR", "qr": "data:image/png;base64,AAA"},
            ),
            patch(
                f"{CLIENT}.get_sales_config",
                return_value={"enabled": True, "persona": {"name": "Ravi"}},
            ),
        ):
            resp = self.client.get(f"/admin/ai-agents/{hire.pk}/")
        self.assertContains(resp, "leadsToday")
        self.assertContains(resp, "data:image/png;base64,AAA")
        self.assertContains(resp, "Set up Arjun")

    def test_sales_config_is_sent_to_artha(self):
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id="cust-1")
        hire = ArthaAgentHire.objects.create(
            agent=self.agent,
            artha_agent_id="sales",
            days=30,
            source="admin",
            request_id="admin-y",
            status="active",
            artha_hire_id="h-2",
        )
        self._login(self.sales)
        with patch(f"{CLIENT}.update_sales_config", return_value={}) as update:
            self.client.post(
                f"/admin/ai-agents/{hire.pk}/sales-config/",
                {
                    "enabled": "on",
                    "persona_name": "Ravi",
                    "product_name": "Term plans",
                    "icp_geography": "Ahmedabad\n380015\n",
                    "schedule_timezone": "Asia/Kolkata",
                    "whatsapp_sessionId": "sess-1",
                },
            )
        customer_id, body = update.call_args.args
        self.assertEqual(customer_id, "cust-1")
        self.assertTrue(body["enabled"])
        self.assertEqual(body["icp"]["geography"], ["Ahmedabad", "380015"])
        self.assertEqual(body["whatsapp"], {"enabled": True, "sessionId": "sess-1"})
        self.assertEqual(body["persona"]["name"], "Ravi")
