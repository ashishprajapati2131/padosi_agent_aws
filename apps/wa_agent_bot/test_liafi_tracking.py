"""LIAFI drop-off reminders, Hub analytics and hardening, on a real (SQLite) database."""

import datetime
import json
from unittest.mock import patch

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
