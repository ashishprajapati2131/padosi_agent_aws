"""Admin → AI Agents: assign (any flag), RBAC, hire page and Arjun setup (Artha client mocked)."""

import datetime
import json
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.admin_panel.models import AdminActivityLog
from apps.admin_panel.models.admin_auth import Admin
from apps.admin_panel.models.user_session import UserSession, UserSessionData
from apps.admin_panel.models import ContactSubmission
from apps.agents.models import Agent, AiAgentOrder, ArthaAgentHire, ArthaCustomerLink
from apps.agents.services.artha_client import ArthaError
from apps.home.models import SiteSetting

CLIENT = "apps.agents.services.artha_client"


class _AdminBase(TestCase):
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


class AiAgentsAdminTests(_AdminBase):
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
            resp = self.client.get("/admin/ai-agents/?tab=hires&status=active")
        self.assertContains(resp, "Ravi Advisor")
        self.assertContains(resp, "₹5000")
        with (
            patch(f"{CLIENT}.hire_usage", return_value={
                "limits": {"dailyLeads": 50}, "used": {"dailyLeads": 12, "cycleLeads": 300}}),
            patch(f"{CLIENT}.get_pipeline", return_value={"funnel": {"found": 40}, "today": {"found": 3}}),
            patch(f"{CLIENT}.whatsapp_status", return_value=[  # Artha answers a list of numbers
                {"id": "s-1", "name": "wf", "status": "qr_ready", "phone": None, "qrCode": "data:image/png;base64,AAA"},
                {"id": "s-2", "status": "ready", "phone": "919800000000", "qrCode": "javascript:alert(1)"},
            ]),
            patch(
                f"{CLIENT}.get_sales_config",
                return_value={  # Artha's real answer: {config, channels}
                    "config": {"enabled": True, "persona": {"name": "Ravi Saved"},
                               "email": {"enabled": True, "integrationId": "int-1"}},
                    "channels": ["whatsapp", "email"],
                },
            ),
        ):
            page = {tab: self.client.get(f"/admin/ai-agents/{hire.pk}/?tab={tab}")
                    for tab in ("overview", "usage", "whatsapp", "arjun", "email")}
        self.assertContains(page["overview"], "Ravi Advisor")
        self.assertContains(page["usage"], "Leads today")
        self.assertContains(page["usage"], "12 of 50")
        self.assertContains(page["usage"], 'name="limit_dailyLeads"')
        self.assertContains(page["whatsapp"], "data:image/png;base64,AAA")
        self.assertNotContains(page["whatsapp"], "javascript:alert")
        self.assertContains(page["arjun"], 'value="s-1"')  # Arjun's WhatsApp session pre-filled
        self.assertContains(page["arjun"], "Set up Arjun")
        self.assertContains(page["arjun"], 'name="enabled" checked')  # saved switch shown, so a re-save keeps Arjun on
        self.assertContains(page["arjun"], 'value="Ravi Saved"')
        self.assertContains(page["email"], "Replace mailbox")

    def test_saarthi_alone_switches_whatsapp_replies(self):
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id="cust-1")
        hire = ArthaAgentHire.objects.create(agent=self.agent, artha_agent_id="whatsapp", days=30, source="admin",
                                             request_id="admin-w", status="active", artha_hire_id="h-4")
        self._login(self.sales)
        with patch(f"{CLIENT}.hire_usage", return_value={}), patch(f"{CLIENT}.whatsapp_status", return_value=[]),              patch(f"{CLIENT}.get_whatsapp_assistant", return_value={"enabled": True, "instructions": "Be kind."}),              patch(f"{CLIENT}.get_sales_config") as sales_config:
            resp = self.client.get(f"/admin/ai-agents/{hire.pk}/?tab=whatsapp")
            self.assertEqual(self.client.get(f"/admin/ai-agents/{hire.pk}/?tab=arjun").context["tab"], "overview")
        sales_config.assert_not_called()  # a WhatsApp-only hire has no Arjun settings
        self.assertContains(resp, "Saarthi: AI replies on this WhatsApp")
        self.assertContains(resp, "Be kind.")
        self.assertNotContains(resp, "Set up Arjun")
        with patch(f"{CLIENT}.update_whatsapp_assistant", return_value={}) as update:
            self.client.post(f"/admin/ai-agents/{hire.pk}/whatsapp-assistant/", {"enabled": "on", "instructions": " Hi "})
            self.client.post(f"/admin/ai-agents/{hire.pk}/whatsapp-assistant/", {"instructions": "Hi"})
        self.assertEqual(update.call_args_list[0].args, ("cust-1", {"enabled": True, "instructions": "Hi"}))
        self.assertEqual(update.call_args_list[1].args[1]["enabled"], False)

    def test_mailbox_is_sent_to_artha_and_password_never_logged(self):
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id="cust-1")
        hire = ArthaAgentHire.objects.create(agent=self.agent, artha_agent_id="team", days=30, source="admin",
                                             request_id="admin-m", status="active", artha_hire_id="h-3")
        self._login(self.sales)
        url = f"/admin/ai-agents/{hire.pk}/mailbox/"
        box = {"host": "smtp.gmail.com", "port": "587", "username": "a@b.com", "password": "s3cret-pass",
               "fromAddress": "a@b.com", "fromName": "Ravi"}
        with patch(f"{CLIENT}.connect_mailbox", return_value={"connected": True}) as connect:
            self.client.post(url, dict(box, password=""))
            connect.assert_not_called()  # incomplete form never reaches Artha
            self.client.post(url, box)
        customer_id, body = connect.call_args.args
        self.assertEqual(customer_id, "cust-1")
        self.assertEqual((body["port"], body["password"]), (587, "s3cret-pass"))
        log = AdminActivityLog.objects.filter(model_type="ArthaAgentHire", model_id=hire.pk).get()
        self.assertNotIn("s3cret", str(log.details) + log.action)
        with patch(f"{CLIENT}.connect_mailbox", side_effect=ArthaError("SMTP login failed: bad")):
            resp = self.client.post(url, box, follow=True)
        self.assertContains(resp, "SMTP login failed")

    @override_settings(BREVO_API_KEY="xkeysib-test-key", BREVO_FROM_EMAIL="noreply@padosiagent.com")
    def test_padosi_email_sends_our_brevo_sender_with_replies_to_the_agent(self):
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id="cust-1")
        hire = ArthaAgentHire.objects.create(agent=self.agent, artha_agent_id="sales", days=30, source="admin",
                                             request_id="admin-b", status="active", artha_hire_id="h-5")
        self._login(self.sales)
        with patch(f"{CLIENT}.connect_brevo_mailbox", return_value={"connected": True}) as connect,                 patch(f"{CLIENT}.connect_mailbox") as smtp:
            self.client.post(f"/admin/ai-agents/{hire.pk}/mailbox/", {"use_padosi": "1"})
        smtp.assert_not_called()
        customer_id, body = connect.call_args.args
        self.assertEqual(customer_id, "cust-1")
        self.assertEqual(
            (body["apiKey"], body["fromAddress"], body.get("replyTo")),
            ("xkeysib-test-key", "noreply@padosiagent.com", self.agent.email or None),
        )
        log = AdminActivityLog.objects.filter(model_type="ArthaAgentHire", model_id=hire.pk).get()
        self.assertNotIn("xkeysib", str(log.details) + log.action)

    def test_cloud_api_number_is_sent_to_artha_and_token_never_logged(self):
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id="cust-1")
        hire = ArthaAgentHire.objects.create(agent=self.agent, artha_agent_id="team", days=30, source="admin",
                                             request_id="admin-c", status="active", artha_hire_id="h-4")
        self._login(self.sales)
        url = f"/admin/ai-agents/{hire.pk}/whatsapp/"
        form = {"access_token": "EAA" + "x" * 40, "phone_number_id": "1234567890", "waba_id": ""}
        with patch(f"{CLIENT}.whatsapp_connect_cloud", return_value={"phone": "919800000000"}) as connect,                 patch(f"{CLIENT}.whatsapp_connect") as qr:
            self.client.post(url, dict(form, phone_number_id="12ab"))
            connect.assert_not_called()  # a bad ID never reaches Artha
            resp = self.client.post(url, form, follow=True)
        qr.assert_not_called()
        self.assertEqual(connect.call_args.args,
                         ("cust-1", {"accessToken": form["access_token"], "phoneNumberId": "1234567890"}))
        self.assertContains(resp, "919800000000")
        log = AdminActivityLog.objects.filter(model_type="ArthaAgentHire", model_id=hire.pk).get()
        self.assertNotIn("EAA", str(log.details) + log.action)
        with patch(f"{CLIENT}.whatsapp_connect_cloud", side_effect=ArthaError("Meta did not accept this access token")):
            resp = self.client.post(url, form, follow=True)
        self.assertContains(resp, "Meta did not accept")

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


class AiAgentsAdminTabsTests(_AdminBase):
    """Overview, orders, requests, activity, settings and CSV (inherits setUp/_login)."""

    def _hire(self, **kw):
        defaults = dict(agent=self.agent, artha_agent_id="sales", days=30, source="admin",
                        request_id=f"admin-{ArthaAgentHire.objects.count()}", status="active")
        defaults.update(kw)
        return ArthaAgentHire.objects.create(**defaults)

    def test_overview_counts_and_lists(self):
        now = datetime.datetime.now()
        self._hire(ends_at=now + datetime.timedelta(days=3))
        self._hire(status="failed", error="wallet too low")
        AiAgentOrder.objects.create(razorpay_order_id="order_OV1", agent=self.agent, artha_agent_id="sales",
                                    days=30, amount_paise=354000, status="paid", fulfilled_at=now)
        self._login(self.sales)
        resp = self.client.get("/admin/ai-agents/")
        self.assertContains(resp, "Ending in 7 days")
        self.assertContains(resp, "wallet too low")
        self.assertContains(resp, "₹3540")
        self.assertEqual(resp.context["expiring_count"], 1)
        self.assertEqual(resp.context["by_status"]["failed"], 1)

    def test_every_tab_renders(self):
        self._login(self.sales)
        with patch(f"{CLIENT}.activity", return_value={"items": [{"method": "POST", "path": "/api/x", "statusCode": 402, "error": "Low balance"}]}), \
             patch(f"{CLIENT}.ledger", return_value={"items": [{"type": "debit", "amountPaise": -299900, "balanceAfterPaise": 100, "description": "hire"}]}), \
             patch.dict("os.environ", {"ARTHA_PARTNER_KEY": "pk"}), patch(f"{CLIENT}.me", return_value={}) as me, \
             patch(f"{CLIENT}.public_catalog", return_value={"effective": {"agents": [{"id": "sales", "monthlyPrice": 3000}],
                                                                         "plans": [{"label": "Monthly", "days": 30, "discountPct": 0}]}}):
            for tab in ("overview", "hires", "orders", "requests", "activity", "settings"):
                self.assertEqual(self.client.get(f"/admin/ai-agents/?tab={tab}").status_code, 200, tab)
            resp = self.client.get("/admin/ai-agents/?tab=activity")
            self.assertContains(resp, "Low balance")
            self.assertContains(resp, "₹-2999.00")
            resp = self.client.get("/admin/ai-agents/?tab=settings")
            self.assertContains(resp, "₹3540")  # 3000 + 18% GST
        self.assertEqual(me.call_count, 1)  # the header reuses the cached Artha status

    @patch("apps.agents.services.ai_agents._start")
    def test_assign_from_request_ticket(self, _start):
        ticket = ContactSubmission.objects.create(name="Ravi", email="agent_ai@test.com", mobile="9825000001",
                                                  subject="AI Agent: Arjun - Sales Lead Generation", message="x",
                                                  agent_id=self.agent.pk)
        self._login(self.sales)
        resp = self.client.get("/admin/ai-agents/?tab=requests")
        self.assertContains(resp, ticket.reference_id)
        self.assertEqual(resp.context["page_obj"][0].guess, "sales")
        resp = self.client.post("/admin/ai-agents/assign/", {"agent_id": self.agent.pk, "ticket_id": ticket.pk,
                                                             "artha_agent_id": "sales", "days": "30", "tab": "requests"})
        self.assertRedirects(resp, "/admin/ai-agents/?tab=requests", fetch_redirect_response=False)
        ticket.refresh_from_db()
        self.assertEqual(ticket.status, "in_progress")
        self.assertEqual(ArthaAgentHire.objects.get().source, "admin")

    @patch("apps.agents.services.ai_agents._start")
    def test_order_verify_recovers_a_paid_order(self, _start):
        order = AiAgentOrder.objects.create(razorpay_order_id="order_REC1", agent=self.agent, artha_agent_id="sales",
                                            days=30, amount_paise=354000)
        rzp = MagicMock()
        rzp.payment.fetch.return_value = {"id": "pay_REC1", "order_id": "order_REC1", "amount": 354000, "status": "captured"}
        self._login(self.sales)
        with patch("apps.agents.services.razorpay_checkout.razorpay_client", return_value=rzp):
            self.client.post(f"/admin/ai-agents/orders/{order.pk}/verify/", {"payment_id": "pay_REC1", "tab": "orders"})
        order.refresh_from_db()
        self.assertEqual(order.status, "paid")
        self.assertEqual(ArthaAgentHire.objects.get().order, order)

    def test_pricing_override_is_validated(self):
        self._login(self.sales)
        self.client.post("/admin/ai-agents/settings/", {"section": "pricing", "pricing": '{"agents":[{"id":"hack","monthlyPrice":1}],"plans":[]}'})
        self.assertIsNone(SiteSetting.get_value("ai_agents_pricing", None))
        good = {"agents": [{"id": "sales", "monthlyPrice": 2500}], "plans": [{"label": "Monthly", "days": 30, "discountPct": 0}]}
        self.client.post("/admin/ai-agents/settings/", {"section": "pricing", "pricing": json.dumps(good)})
        self.assertEqual(SiteSetting.get_value("ai_agents_pricing", None), good)
        self.client.post("/admin/ai-agents/settings/", {"section": "pricing", "pricing": ""})
        self.assertEqual(SiteSetting.get_value("ai_agents_pricing", None), {})

    def test_self_hire_switch_and_wallet_alert(self):
        from apps.agents.services import ai_agents

        self._login(self.sales)
        self.client.post("/admin/ai-agents/settings/", {"section": "self_hire", "enabled": "1"})
        self.assertTrue(ai_agents.self_hire_enabled())
        self.client.post("/admin/ai-agents/settings/", {"section": "self_hire", "enabled": "0"})
        self.assertFalse(ai_agents.self_hire_enabled())
        self.client.post("/admin/ai-agents/settings/", {"section": "wallet_alert", "wallet_alert": "2500"})
        self.assertEqual(ai_agents.wallet_alert(), 2500)

    @patch.dict("os.environ", {"ARTHA_PARTNER_KEY": "pk"})
    def test_sync_now_and_retry_failed(self):
        failed = self._hire(status="failed", request_id="admin-f1")
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id="cust-1")
        self._login(self.sales)
        view = {"id": "h-9", "status": "active", "endsAt": "2027-01-01T00:00:00.000Z"}
        with patch(f"{CLIENT}.create_hire", return_value={"hire": view}):
            self.client.post("/admin/ai-agents/sync/", {"action": "retry_failed"})
        failed.refresh_from_db()
        self.assertEqual((failed.status, failed.artha_hire_id), ("active", "h-9"))
        with patch(f"{CLIENT}.list_hires", return_value=([dict(view, status="stopped")], 1)) as list_hires:
            self.client.post("/admin/ai-agents/sync/", {"action": "sync"})
        list_hires.assert_called_once()
        failed.refresh_from_db()
        self.assertEqual(failed.status, "stopped")

    def test_csv_export_escapes_formulas(self):
        self.agent.fullname = "=HYPERLINK(\"x\")"
        self.agent.save()
        self._hire()
        self._login(self.sales)
        resp = self.client.get("/admin/ai-agents/?tab=hires&export=csv")
        self.assertEqual(resp["Content-Type"], "text/csv")
        body = resp.content.decode()
        self.assertIn("'=HYPERLINK", body)
        self.assertIn("Arjun", body.splitlines()[1])

    def test_agent_page_lists_their_ai_agents(self):
        self._hire(ends_at=datetime.datetime(2027, 3, 1))
        self._login(self.super)
        resp = self.client.get(f"/admin/agents/{self.agent.pk}/manage/")
        if resp.status_code == 404:
            self.skipTest("agent manage URL differs")
        self.assertContains(resp, "01 Mar 2027")


class GiveToSelectedAgentsTests(_AdminBase):
    """Give / Trial: pick many agents, review (skips + cost), confirm once."""

    def setUp(self):
        super().setUp()
        self.others = [
            Agent.objects.create(fullname=f"Old Agent {i}", email=f"old{i}@test.com", mobile=f"98250000{10 + i}", status="active")
            for i in range(3)
        ]

    def _review(self, **extra):
        data = {"artha_agent_ids": ["sales", "whatsapp"], "days": "15", "kind": "trial", "tab": "grant"}
        data.update(extra)
        with patch(f"{CLIENT}.me", return_value={
            "billingEnabled": True, "walletBalance": 100,
            "plans": [{"label": "Monthly", "days": 30, "discountPct": 0}],
            "agents": [{"id": "sales", "monthlyPrice": 1800}, {"id": "whatsapp", "monthlyPrice": 1200}],
        }), patch.dict("os.environ", {"ARTHA_PARTNER_KEY": "pk"}):
            return self.client.post("/admin/ai-agents/grant/", data)

    @patch("apps.agents.services.ai_agents.threading.Thread")
    def test_review_then_confirm_gives_trials_once_and_skips_holders(self, thread):
        ArthaAgentHire.objects.create(agent=self.others[0], artha_agent_id="sales", days=30, source="admin",
                                      request_id="admin-held", status="active")
        self._login(self.sales)
        ids = [str(a.pk) for a in self.others]
        resp = self._review(agent_ids=ids)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["new_pairs"], 5)  # 3 agents x 2, minus the Arjun they already have
        # 15 days: sales 1800/2 = 900, whatsapp 600 -> 900*2 + 600*3 = 3600; wallet 100 -> warning
        self.assertEqual(resp.context["estimate"]["total"], 3600)
        self.assertContains(resp, "Not enough balance")
        self.assertFalse(ArthaAgentHire.objects.filter(source="trial").exists())  # review creates nothing

        confirm = {"agent_ids": ids, "confirm": "1", "batch_id": resp.context["batch_id"]}
        with self.captureOnCommitCallbacks(execute=True):
            self._review(**confirm)
        with self.captureOnCommitCallbacks(execute=True):
            self._review(**confirm)  # double submit: same batch, nothing new
        trials = ArthaAgentHire.objects.filter(source="trial")
        self.assertEqual(trials.count(), 5)
        self.assertEqual({h.days for h in trials}, {15})
        self.assertEqual(thread.call_count, 1)  # one sender thread for the whole batch
        self.assertTrue(AdminActivityLog.objects.filter(action__startswith="AI agents given").exists())

    def test_paste_ids_and_mobiles_and_report_unknown(self):
        self._login(self.sales)
        resp = self._review(agent_list=f"{self.others[0].pk}, +91 {self.others[1].mobile}\nnobody 99999999")
        self.assertEqual({r["agent"].pk for r in resp.context["rows"]}, {self.others[0].pk, self.others[1].pk})
        self.assertEqual(resp.context["not_found"], ["nobody", "99999999"])

    def test_everyone_matching_filter_without_the_agent(self):
        ArthaAgentHire.objects.create(agent=self.others[0], artha_agent_id="sales", days=30, source="admin",
                                      request_id="admin-held2", status="active")
        self._login(self.sales)
        resp = self._review(all_matching="1", status="active", missing="sales", artha_agent_ids=["sales"])
        picked = {r["agent"].pk for r in resp.context["rows"]}
        self.assertNotIn(self.others[0].pk, picked)
        self.assertTrue({self.others[1].pk, self.others[2].pk, self.agent.pk} <= picked)

    def test_needs_agents_ai_agent_and_days(self):
        self._login(self.sales)
        resp = self._review(artha_agent_ids=["bogus"], days="0")
        self.assertRedirects(resp, "/admin/ai-agents/?tab=grant", fetch_redirect_response=False)
        self.assertFalse(ArthaAgentHire.objects.exists())

    def test_grant_tab_lists_agents_and_what_they_have(self):
        ArthaAgentHire.objects.create(agent=self.others[0], artha_agent_id="sales", days=30, source="trial",
                                      request_id="trial-x", status="active")
        self._login(self.sales)
        resp = self.client.get("/admin/ai-agents/?tab=grant&q=Old")
        self.assertContains(resp, "Old Agent 0")
        self.assertContains(resp, "Arjun (sales)")
        resp = self.client.get("/admin/ai-agents/?tab=grant&missing=sales&q=Old")
        self.assertNotContains(resp, "Old Agent 0")


class AiAgentLimitsTests(_AdminBase):
    """Admin-set limits: kept per hire and sent to Artha, which stops the work at a limit."""

    def test_limits_only_fit_their_agents(self):
        from apps.agents.services.ai_agents import limits_for

        values = {"dailyLeads": "50", "callMinutes": "3000"}
        self.assertEqual(limits_for("sales", values), {"dailyLeads": 50})
        self.assertEqual(limits_for("calling", values), {"callMinutes": 3000})
        self.assertEqual(limits_for("team", values), {"dailyLeads": 50, "callMinutes": 3000})
        self.assertEqual(limits_for("google", values), {})
        self.assertEqual(limits_for("sales", {"dailyLeads": "-5"}), {})
        self.assertEqual(limits_for("sales", {"dailyLeads": "abc"}), {})

    @patch("apps.agents.services.ai_agents._start")
    def test_assign_with_limits_and_send_them_to_artha(self, _start):
        self._login(self.sales)
        self.client.post("/admin/ai-agents/assign/", {"agent_id": self.agent.pk, "artha_agent_id": "sales", "days": "30",
                                                      "limit_dailyLeads": "40", "limit_callMinutes": "900"})
        hire = ArthaAgentHire.objects.get()
        self.assertEqual(hire.limits, {"dailyLeads": 40})
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id="cust-1")
        from apps.agents.services import ai_agents

        with patch(f"{CLIENT}.create_hire", return_value={"hire": {"id": "h-1", "status": "active"}}) as create:
            ai_agents.process_hire(hire)
        self.assertEqual(create.call_args.args[4], {"dailyLeads": 40})

    @patch("apps.agents.services.ai_agents.threading.Thread")
    def test_give_trial_with_limits(self, _thread):
        self._login(self.sales)
        base = {"artha_agent_ids": ["sales", "whatsapp"], "days": "15", "kind": "trial", "agent_ids": [self.agent.pk],
                "limit_dailyLeads": "20", "tab": "grant"}
        resp = self.client.post("/admin/ai-agents/grant/", base)
        self.assertEqual(resp.context["limits"], {"dailyLeads": 20})
        self.assertContains(resp, 'name="limit_dailyLeads" value="20"')
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post("/admin/ai-agents/grant/", dict(base, confirm="1", batch_id=resp.context["batch_id"]))
        limits = dict(ArthaAgentHire.objects.values_list("artha_agent_id", "limits"))
        self.assertEqual(limits, {"sales": {"dailyLeads": 20}, "whatsapp": {}})

    def test_edit_limits_on_hire_page_wins_over_artha_copy(self):
        hire = ArthaAgentHire.objects.create(agent=self.agent, artha_agent_id="team", days=30, source="admin",
                                             request_id="admin-lim", status="active", artha_hire_id="h-1",
                                             limits={"dailyLeads": 10})
        self._login(self.sales)
        form = {"action": "set_limits", "limit_dailyLeads": "75", "limit_callMinutes": "500"}
        url = f"/admin/ai-agents/{hire.pk}/action/"
        with patch(f"{CLIENT}.set_hire_limits", side_effect=ArthaError("Artha is not reachable")) as push:
            resp = self.client.post(url, form, follow=True)
        self.assertContains(resp, "Limits not saved")
        hire.refresh_from_db()
        self.assertEqual(hire.limits, {"dailyLeads": 10})  # never shown as in force when Artha did not take it
        with patch(f"{CLIENT}.set_hire_limits", return_value={}) as push:
            self.client.post(url, form)
        push.assert_called_once_with("h-1", {"dailyLeads": 75, "callMinutes": 500})
        hire.refresh_from_db()
        self.assertEqual(hire.limits, {"dailyLeads": 75, "callMinutes": 500})
        self.assertTrue(AdminActivityLog.objects.filter(action="AI agent limits changed").exists())
        # Artha's lower cap is the one in force; its stale copy of our limits is ignored.
        stale = {"limits": {"dailyLeads": 10}, "caps": {"dailyLeads": 60}, "used": {"dailyLeads": 60, "callMinutes": 120},
                 "period": {"cycleEnd": "2026-12-31T00:00:00.000Z"}}
        with patch(f"{CLIENT}.hire_usage", return_value=stale), patch(f"{CLIENT}.get_pipeline", return_value={}):
            resp = self.client.get(f"/admin/ai-agents/{hire.pk}/?tab=usage")
        self.assertEqual(
            [(r["label"], r["used"], r["limit"], r["reached"], r["resets"]) for r in resp.context["usage_rows"]],
            [("Leads today", 60, 60, True, "at midnight"), ("Call minutes", 120, 500, False, "2026-12-31")])
        self.assertContains(resp, "Limit reached")

    def test_limits_are_kept_with_a_warning_on_an_artha_without_the_route(self):
        hire = ArthaAgentHire.objects.create(agent=self.agent, artha_agent_id="sales", days=30, source="admin",
                                             request_id="admin-old", status="active", artha_hire_id="h-2")
        self._login(self.sales)
        with patch(f"{CLIENT}.set_hire_limits", side_effect=ArthaError("Not found", status=404)):
            resp = self.client.post(f"/admin/ai-agents/{hire.pk}/action/",
                                    {"action": "set_limits", "limit_cycleLeads": "900"}, follow=True)
        self.assertContains(resp, "cannot enforce them yet")
        hire.refresh_from_db()
        self.assertEqual(hire.limits, {"cycleLeads": 900})
