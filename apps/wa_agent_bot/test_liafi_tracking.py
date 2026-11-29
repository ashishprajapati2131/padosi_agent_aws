"""LIAFI drop-off reminders, Hub analytics and hardening, on a real (SQLite) database."""

import datetime
import json
import os
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase

from apps.agents.models import Agent, AgentSubscription
from apps.home.models.site_setting import SiteSetting
from apps.wa_agent_bot.models import WaBotSession
from apps.wa_agent_bot.services import liafi_flow

NOON = datetime.datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
SEND = "apps.wa_agent_bot.services.message_sender.send_text_message"


def liafi_session(phone="919800000001", step="email", hours_ago=5, **data):
    return WaBotSession.objects.create(
        phone_number=phone,
        state=WaBotSession.STATE_LIAFI,
        registration_data={"liafi": {"language": data.pop("language", "en")}, **data},
        session_context={"liafi_step": step},
        last_message_at=NOON - datetime.timedelta(hours=hours_ago),
    )



class FreshSettings(TestCase):
    """SiteSetting caches every row in the shared cache, which a test rollback does not clear."""

    def setUp(self):
        SiteSetting.flush_cache()
        self.addCleanup(SiteSetting.flush_cache)


class ReminderTests(FreshSettings):
    @patch(SEND, return_value={"success": True})
    def test_one_reminder_per_step_with_the_same_question(self, send):
        session = liafi_session(fullname="Ramesh Patel")
        self.assertEqual(liafi_flow.send_due_reminders(now=NOON), 1)
        phone, text = send.call_args[0][:2]
        self.assertEqual(phone, "919800000001")
        self.assertIn("not complete yet", text)
        self.assertIn("Email Address", text)
        self.assertEqual(send.call_args.kwargs["category"], "liafi_reminder")

        self.assertEqual(
            liafi_flow.send_due_reminders(now=NOON), 0
        )  # not again for the same step

        session.refresh_from_db()
        session.session_context = {**session.session_context, "liafi_step": "branch"}
        session.save()
        self.assertEqual(
            liafi_flow.send_due_reminders(now=NOON), 1
        )  # moved on and stopped again
        self.assertIn("Branch Code", send.call_args[0][1])
        session.refresh_from_db()
        self.assertEqual(session.session_context["liafi_reminder"]["count"], 2)

    @patch(SEND, return_value={"success": True})
    def test_unpaid_agent_gets_the_payment_link_in_their_language(self, send):
        liafi_session(
            step="profile",
            language="gu",
            payment_link="https://rzp.io/l/abc",
            plan_name="Professional Presence",
            plan_total=11799,
        )
        liafi_flow.send_due_reminders(now=NOON)
        text = send.call_args[0][1]
        self.assertIn("https://rzp.io/l/abc", text)
        self.assertIn("Professional Presence", text)
        self.assertIn("રજિસ્ટ્રેશન", text)

    @patch(SEND, return_value={"success": True})
    def test_who_is_never_reminded(self, send):
        liafi_session(phone="919800000002", hours_ago=1)  # answered recently
        liafi_session(phone="919800000003", hours_ago=24 * 8)  # too old
        liafi_session(phone="919800000006", step="menu")  # only saw the welcome (e.g. a customer saying hi)
        liafi_session(phone="919800000007", step="lang")
        paid = liafi_session(phone="919800000004")
        paid.is_registered = True
        paid.save()
        WaBotSession.objects.create(
            phone_number="919800000005",
            state=WaBotSession.STATE_ASK_EMAIL,
            last_message_at=NOON - datetime.timedelta(hours=5),
        )  # normal flow
        self.assertEqual(liafi_flow.send_due_reminders(now=NOON), 0)
        send.assert_not_called()

    @patch(SEND, return_value={"success": True})
    def test_quiet_hours_and_switch_off(self, send):
        liafi_session()
        self.assertEqual(liafi_flow.send_due_reminders(now=NOON.replace(hour=22)), 0)
        SiteSetting.set_value(liafi_flow.SETTING_REMINDER_ON, False)
        self.assertEqual(liafi_flow.send_due_reminders(now=NOON), 0)
        send.assert_not_called()

    @patch(SEND, return_value={"success": True})
    def test_hours_come_from_the_hub_setting(self, send):
        liafi_session(hours_ago=5)
        SiteSetting.set_value(liafi_flow.SETTING_REMINDER_HOURS, 6)
        self.assertEqual(liafi_flow.send_due_reminders(now=NOON), 0)
        SiteSetting.set_value(liafi_flow.SETTING_REMINDER_HOURS, 4)
        self.assertEqual(liafi_flow.send_due_reminders(now=NOON), 1)

    @patch(SEND, return_value={"success": False, "error": "OpenWA down"})
    def test_failed_send_is_retried_next_run(self, send):
        session = liafi_session()
        self.assertEqual(liafi_flow.send_due_reminders(now=NOON), 0)
        session.refresh_from_db()
        self.assertNotIn("step", session.session_context.get("liafi_reminder") or {})
        send.return_value = {"success": True}
        self.assertEqual(liafi_flow.send_due_reminders(now=NOON), 1)


class AnalyticsTests(FreshSettings):
    def test_funnel_stuck_list_and_plans(self):
        liafi_session(phone="919800000011", step="menu")
        liafi_session(phone="919800000012", step="email", fullname="Asha")
        liafi_session(
            phone="919800000013",
            step="profile",
            fullname="Ravi",
            plan_name="Professional Presence",
        )
        paid = liafi_session(phone="919800000014", step="profile")
        paid.state, paid.is_registered = WaBotSession.STATE_LOGGED_IN, True
        paid.save()
        agent = Agent.objects.create(
            fullname="Paid Agent",
            email="paid@example.com",
            mobile="9800000014",
            status="pending_approval",
            registration_draft={"liafi": {}},
        )
        paid.agent = agent  # LIAFI agents are found through their bot session
        paid.save()
        AgentSubscription.objects.create(
            agent=agent,
            selected_plan="professional",
            registration_amount=11799,
            payment_status="completed",
        )

        data = liafi_flow.analytics()
        reached = {row["label"]: row["reached"] for row in data["funnel"]}
        self.assertEqual(reached["Started"], 4)
        self.assertEqual(reached["Email"], 3)
        self.assertEqual(reached["Profile + payment link"], 2)
        self.assertEqual(reached["Paid"], 1)
        self.assertEqual(
            {s["phone"] for s in data["stuck"]},
            {"919800000011", "919800000012", "919800000013"},
        )
        self.assertEqual(data["plans"][0]["selected_plan"], "professional")
        self.assertEqual(data["revenue"], 11799)


class HubReminderSettingTests(FreshSettings):
    def _post(self, body):
        from apps.admin_panel.views import wa_bot_admin

        request = RequestFactory().post(
            "/admin/whatsapp/save-liafi/",
            data=json.dumps(body),
            content_type="application/json",
        )
        with (
            patch.object(wa_bot_admin, "_get_admin_from_session", return_value=1),
            patch.object(wa_bot_admin, "_log_admin_action"),
        ):
            return json.loads(wa_bot_admin.wa_bot_save_liafi(request).content)

    def test_saves_hours_and_switch(self):
        self.assertTrue(
            self._post({"reminder_enabled": False, "reminder_hours": "6"})["success"]
        )
        self.assertEqual(liafi_flow.reminder_settings(), {"enabled": False, "hours": 6})

    def test_rejects_out_of_range_hours(self):
        self.assertFalse(
            self._post({"reminder_enabled": True, "reminder_hours": "0"})["success"]
        )
        self.assertFalse(
            self._post({"reminder_enabled": True, "reminder_hours": "lots"})["success"]
        )
        self.assertEqual(
            liafi_flow.reminder_settings()["hours"], liafi_flow.DEFAULT_REMINDER_HOURS
        )


class HardeningTests(FreshSettings):
    def test_one_number_cannot_mint_endless_liafi_accounts(self):
        from apps.wa_agent_bot.services.state_machine import process_message

        for i in range(liafi_flow.MAX_LIAFI_ACCOUNTS_PER_NUMBER):
            Agent.objects.create(
                fullname=f"A{i}",
                email=f"a{i}@example.com",
                mobile="9800000021",
                status="pending_payment",
                registration_draft={"liafi": {}},
            )
        session = liafi_session(
            phone="919800000021",
            step="branch",
            fullname="Fourth",
            email="fourth@example.com",
        )
        reply = process_message(session, "VJA-04")
        self.assertIn("maximum number", reply)
        self.assertFalse(Agent.objects.filter(email="fourth@example.com").exists())

    def test_branch_code_drops_control_characters(self):
        from apps.wa_agent_bot.services.state_machine import process_message

        session = liafi_session(
            phone="919800000022",
            step="branch",
            fullname="Ravi Kumar",
            email="ravi.k@example.com",
        )
        with patch(
            "apps.wa_agent_bot.services.payment_service.razorpay_client",
            return_value=None,
        ):
            process_message(session, "VJA\x00-\x1b01")
        agent = Agent.objects.get(email="ravi.k@example.com")
        self.assertEqual(agent.registration_draft["liafi"]["branch_code"], "VJA-01")

    def test_unpaid_preview_page_is_not_indexed(self):
        from apps.wa_agent_bot.services.state_machine import process_message

        session = liafi_session(
            phone="919800000023",
            step="branch",
            fullname="Meera Shah",
            email="meera@example.com",
        )
        with patch(
            "apps.wa_agent_bot.services.payment_service.razorpay_client",
            return_value=None,
        ):
            process_message(session, "VJA-05")
        agent = Agent.objects.get(email="meera@example.com")
        response = self.client.get(f"/profile/{agent.agent_slug}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get("X-Robots-Tag"), "noindex, nofollow")


class BotErrorVisibilityTests(FreshSettings):
    @patch.dict("os.environ", {"WA_BOT_WEBHOOK_SECRET": "s3cret"})
    def test_a_crash_in_the_bot_is_shown_in_hub_diagnostics(self):
        from django.core.cache import cache

        from apps.wa_agent_bot import views
        from apps.wa_agent_bot.services import webhook_trace

        cache.delete(webhook_trace.TRACE_KEY)
        body = {"event": "message.received", "data": {"from": "919800000031@c.us", "body": "VJA-01", "id": "m-crash-1"}}
        request = RequestFactory().post("/wa-bot/webhook/?token=s3cret", data=json.dumps(body), content_type="application/json")
        with patch.object(views, "process_message", side_effect=RuntimeError("boom at branch")), patch.object(
            views, "send_text_message", return_value={"success": True}
        ) as send:
            views.webhook_receiver(request)
        self.assertIn("something went wrong", send.call_args[0][1])
        event = webhook_trace.recent()[0]
        self.assertEqual(event["outcome"], webhook_trace.FAILED)
        self.assertIn("RuntimeError: boom at branch", event["detail"])

    def test_per_number_cap_ignores_drafts_that_are_not_json_objects(self):
        Agent.objects.create(fullname="Legacy", email="legacy@example.com", mobile="9800000032", registration_draft="")
        session = liafi_session(phone="919800000032", step="branch")
        self.assertFalse(liafi_flow._too_many_accounts(session, "9800000032"))


class AdminEditableMessageTests(FreshSettings):
    """LIAFI texts can be edited in Hub → Messages & Keywords (same store as the other bot messages)."""

    def setUp(self):
        super().setUp()
        from apps.wa_agent_bot.services import message_templates as mt

        self.mt = mt

    def test_every_liafi_message_is_listed_with_a_valid_default(self):
        names = [k for k in self.mt.TEMPLATES if k.startswith("liafi_")]
        self.assertIn("liafi_welcome", names)
        self.assertIn("liafi_activatedIntro", names)
        for name in names:
            self.assertEqual(self.mt.template_errors(name, self.mt.TEMPLATES[name]["default"]), [], name)

    def test_welcome_has_no_gift_or_lucky_draw(self):
        welcome = liafi_flow._t("en", "welcome")
        self.assertNotIn("Gift", welcome)
        self.assertNotIn("Lucky", welcome)
        self.assertIn("1️⃣ 🚀 Register Now", welcome)

    def test_admin_english_edit_is_used(self):
        SiteSetting.set_value(self.mt.TEMPLATES_SETTING, {"liafi_askName": "Your full name please:"})
        self.assertEqual(liafi_flow._t("en", "askName"), "Your full name please:")

    def test_admin_translation_is_used_for_that_language_only(self):
        SiteSetting.set_value(self.mt.I18N_SETTING, {"liafi_askName": {"gu": "તમારું નામ લખો:"}})
        self.assertEqual(liafi_flow._t("gu", "askName"), "તમારું નામ લખો:")
        self.assertIn("पूरा नाम", liafi_flow._t("hi", "askName"))  # built-in Hindi untouched

    def test_broken_edit_falls_back_to_built_in(self):
        SiteSetting.set_value(self.mt.TEMPLATES_SETTING, {"liafi_profile": "Hi {nme}, see {link}"})
        self.assertIn("Congratulations {name}", liafi_flow._t("en", "profile"))


class CostingTests(FreshSettings):
    """Hub → LIAFI cost & revenue: per-agent cost of the flow and what the event cost and earned."""

    def test_one_paid_agent_breakdown(self):
        rates = {"service_rate": 0.115, "gst_pct": 18.0, "gateway_pct": 2.0}
        money = liafi_flow._money(1180, rates, 5)
        self.assertAlmostEqual(money["gst"], 180)
        self.assertAlmostEqual(money["gateway"], 1180 * 0.02 * 1.18)
        self.assertAlmostEqual(money["whatsapp"], 5 * 0.115 * 1.18)
        self.assertAlmostEqual(money["net"], 1000 - money["gateway"] - money["whatsapp"])

    def test_counts_only_liafi_messages_and_the_monthly_free_allowance(self):
        from apps.wa_agent_bot.models import WaBotMessageLog as Log

        session = liafi_session()
        other = WaBotSession.objects.create(phone_number="919800000009")
        for status in (Log.STATUS_SENT, Log.STATUS_SENT, Log.STATUS_FAILED):
            Log.objects.create(session=session, direction=Log.DIRECTION_OUT, status=status, content="x")
        Log.objects.create(session=session, direction=Log.DIRECTION_IN, status=Log.STATUS_RECEIVED, content="hi")
        Log.objects.create(session=other, direction=Log.DIRECTION_OUT, content="not LIAFI")
        # Rates are mocked, not saved: parallel test workers share the SiteSetting cache (CI on Linux).
        rates = {**{k.removeprefix("liafi_cost_"): float(d) for k, _, d in liafi_flow.COST_SETTINGS},
                 "free_service": 1.0}
        with patch.object(liafi_flow, "cost_rates", return_value=rates):
            c = liafi_flow.costing(liafi_flow.analytics())
        a, per_msg = c["actual"], c["one_run"]["per_msg"]
        self.assertAlmostEqual(per_msg, 0.115 * 1.18)
        self.assertEqual((a["users"], a["sent"], a["failed"], a["received"]), (1, 2, 1, 1))
        self.assertAlmostEqual(a["whatsapp"], 2 * per_msg)
        self.assertEqual((a["month_sent"], a["month_billable"]), (3, 2))  # whole number, minus 1 free
        self.assertEqual(c["one_run"]["msgs_form"], 4)
        self.assertEqual(c["one_run"]["msgs_typed"], 6)

    def test_hub_saves_rates_and_rejects_bad_ones(self):
        from apps.admin_panel.views import wa_bot_admin

        def post(body):
            req = RequestFactory().post("/admin/whatsapp/liafi-costs/", data=json.dumps(body),
                                        content_type="application/json")
            req.session = {}
            with patch.object(wa_bot_admin, "_get_admin_from_session", return_value=1):
                return json.loads(wa_bot_admin.wa_bot_save_liafi_costs(req).content)

        good = {key: 1 for key, _, _ in liafi_flow.COST_SETTINGS}
        # Not saved for real: parallel test workers share the SiteSetting cache, so other tests would see it.
        with patch.object(SiteSetting, "set_value") as set_value:
            self.assertFalse(post({**good, "liafi_cost_gst_pct": "abc"})["success"])
            self.assertFalse(post({**good, "liafi_cost_gst_pct": -5})["success"])
            set_value.assert_not_called()
            self.assertTrue(post({**good, "liafi_cost_service_rate": 0.2})["success"])
        set_value.assert_any_call("liafi_cost_service_rate", 0.2, group="whatsapp")
        self.assertEqual(set_value.call_count, len(liafi_flow.COST_SETTINGS))


class DeletedAgentTests(FreshSettings):
    """Testing from one phone: the agent made last time is deleted (admin, SQL), then LIAFI again."""

    def _session_linked_to_deleted_agent(self, step="branch"):
        from django.db import connection

        old = Agent.objects.create(fullname="Old Test", email="old@example.com", mobile="9800000001",
                                   status="pending_payment")
        session = liafi_session(step=step, fullname="Ramesh Patel", email="ramesh@example.com")
        session.agent = old
        session.save()
        with connection.cursor() as cursor:  # outside Django, so agent_id is left behind
            cursor.execute("DELETE FROM agents WHERE id = %s", [old.id])
        return WaBotSession.objects.get(pk=session.pk), old.id

    def test_branch_code_after_the_agent_was_deleted_reserves_a_new_profile(self):
        from apps.wa_agent_bot.services.state_machine import process_message

        session, old_id = self._session_linked_to_deleted_agent()
        reply = process_message(session, "VJA-01")
        session.refresh_from_db()
        self.assertEqual(session.session_context["liafi_step"], "profile")
        self.assertNotEqual(session.agent_id, old_id)
        self.assertEqual(session.agent.email, "ramesh@example.com")
        self.assertIn("Ramesh Patel", reply)

    def test_drop_missing_agent_clears_the_link(self):
        session, _ = self._session_linked_to_deleted_agent()
        session.is_registered = True
        session.drop_missing_agent()
        session.refresh_from_db()
        self.assertIsNone(session.agent_id)
        self.assertFalse(session.is_registered)

    def test_any_failure_asks_again_with_support_numbers(self):
        from apps.wa_agent_bot.services import webhook_trace

        session = liafi_session(step="branch", fullname="Ramesh Patel", email="ramesh@example.com")
        with patch.object(liafi_flow, "handle", side_effect=RuntimeError("boom")), \
                patch.object(webhook_trace, "record") as record:
            reply = liafi_flow.safe_handle(session, "VJA-01", "vja-01")
        self.assertIn("send your answer again", reply)
        self.assertIn(liafi_flow.DEFAULT_SUPPORT, reply)
        self.assertIn("step: branch", record.call_args[0][1])


class LiafiPreviewImageTests(FreshSettings):
    """The "Preview Your Profile" link shows the agent's card in WhatsApp before payment."""

    def _image_status(self, **draft):
        agent = Agent.objects.create(fullname="Parth Sadhu", email="parth@example.com", mobile="9800000031",
                                     status="pending_payment", registration_draft=draft)
        with patch("apps.agents.services.og_image.render_and_cache", return_value=b"jpeg-bytes"):
            response = self.client.get(f"/og-image/{agent.id}/preview.jpg", HTTP_USER_AGENT="WhatsApp/2.23")
        return response.status_code, response.get("Content-Type", "")

    def test_unpaid_liafi_agent_card_image_is_served(self):
        self.assertEqual(self._image_status(liafi={}), (200, "image/jpeg"))

    def test_other_unpaid_agents_stay_hidden(self):
        self.assertNotEqual(self._image_status(source="website")[0], 200)


class InvoiceDeliveryTests(FreshSettings):
    """After payment the invoice PDF goes by email (welcome email) and, for bot signups, on WhatsApp."""

    def setUp(self):
        super().setUp()
        import tempfile

        handle = tempfile.NamedTemporaryFile(suffix=".pdf", delete=False)
        handle.write(b"%PDF-1.4 test")
        handle.close()
        self.pdf = handle.name
        self.addCleanup(os.remove, self.pdf)
        self.agent = Agent.objects.create(fullname="Parth Sadhu", email="parth@example.com", mobile="9800000041",
                                          status="active")
        self.invoice = MagicMock(invoice_number="PA/2026/0042", pk=42, pdf_path="invoices/x.pdf")

    def _fulfil(self):
        from apps.agents.services import post_payment

        subscription = MagicMock(selected_plan="Professional", razorpay_payment_id="pay_ABC",
                                 razorpay_order_id="plink_ABC", agent=self.agent)
        with patch("apps.agents.services.invoice.invoice_service.generate_from_subscription",
                   return_value=self.invoice), \
                patch("apps.agents.services.invoice.invoice_service.sync_to_google_sheet"), \
                patch("apps.agents.services.brevo.email_service.send_welcome", return_value=True) as email, \
                patch.object(post_payment.os.path, "join", return_value=self.pdf), \
                patch("apps.wa_agent_bot.services.message_sender.send_document_message",
                      return_value={"success": True}) as whatsapp:
            post_payment.fulfill_invoice_and_welcome(self.agent, subscription)
        return email, whatsapp

    def test_bot_signup_gets_the_pdf_on_whatsapp_and_by_email(self):
        WaBotSession.objects.create(phone_number="919800000041", agent=self.agent)
        email, whatsapp = self._fulfil()
        self.assertEqual(email.call_args.kwargs["attachment_path"], self.pdf)  # email carries the PDF
        phone, path, filename = whatsapp.call_args[0][:3]
        self.assertEqual((phone, path), ("919800000041", self.pdf))
        self.assertEqual(filename, "PadosiAgent-Invoice-PA-2026-0042.pdf")
        self.assertIn("PA/2026/0042", whatsapp.call_args.kwargs["caption"])

    def test_website_signup_gets_email_only(self):
        email, whatsapp = self._fulfil()
        email.assert_called_once()
        whatsapp.assert_not_called()

    def test_whatsapp_failure_never_breaks_fulfilment(self):
        from apps.agents.services import post_payment

        WaBotSession.objects.create(phone_number="919800000041", agent=self.agent)
        with patch("apps.wa_agent_bot.services.message_sender.send_document_message", side_effect=RuntimeError):
            self.assertIsNone(post_payment.send_invoice_on_whatsapp(self.agent, self.invoice, self.pdf))

    @patch("apps.wa_agent_bot.services.message_sender._log_outbound")
    @patch("apps.wa_agent_bot.services.message_sender._get_config",
           return_value={"base_url": "https://wa.example", "session_id": "s1", "api_key": "k"})
    @patch("apps.wa_agent_bot.services.message_sender.requests.post")
    def test_document_request_sends_the_file_bytes(self, post, _cfg, _log):
        import base64

        from apps.wa_agent_bot.services.message_sender import send_document_message

        post.return_value = MagicMock(status_code=201, text="{}")
        self.assertTrue(send_document_message("919800000041", self.pdf, "inv.pdf", "Invoice")["success"])
        body = post.call_args[1]["json"]
        self.assertTrue(post.call_args[0][0].endswith("/messages/send-document"))
        self.assertEqual(base64.b64decode(body["base64"]), b"%PDF-1.4 test")
        self.assertEqual((body["mimetype"], body["filename"]), ("application/pdf", "inv.pdf"))
