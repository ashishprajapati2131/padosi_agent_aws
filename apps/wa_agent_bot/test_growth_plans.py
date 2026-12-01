"""WhatsApp bot sells the live Digital Growth Plans instead of Starter/Professional."""

from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.test import TestCase

from apps.agents.models import AgentSubscription
from apps.agents.services import growth_plans as gp
from apps.wa_agent_bot.models import WaBotSession
from apps.wa_agent_bot.services import payment_service
from apps.wa_agent_bot.services.state_machine import process_message


def _turn_on(**plan_overrides):
    c = gp.default_config()
    c["enabled"] = True
    for slug, fields in plan_overrides.items():
        c["plans"][slug].update(fields)
    gp.save_config(c)


def _rzp_client():
    client = MagicMock()
    client.payment_link.create.return_value = {
        "id": "plink_gp1",
        "short_url": "https://rzp.io/gp",
    }
    return client


class GrowthPlanBotTests(TestCase):
    def setUp(self):
        self.session = WaBotSession.objects.create(
            phone_number="919811100001",
            state=WaBotSession.STATE_ASK_PLAN,
            registration_data={
                "fullname": "Growth Buyer",
                "email": "growth.buyer@example.com",
                "mobile": "9811100001",
                "state": "Gujarat",
                "agent_pincode": "380001",
                "experience_range": "2-5 years",
                "segments": ["health"],
            },
        )

    def _pick(self, text):
        client = _rzp_client()
        with patch.object(payment_service, "razorpay_client", return_value=client):
            reply = process_message(self.session, text)
        return reply, client

    def test_live_menu_lists_growth_plans(self):
        _turn_on()
        menu = payment_service.format_plan_selection_message()
        for name in ("Starter", "Professional", "Growth", "Legacy", "Limited Edition"):
            self.assertIn(name, menu)
        self.assertNotIn("Digital Presence", menu)
        self.assertIn("₹58,999", menu)  # Growth: 49,999 + 18% GST, rounded
        self.assertEqual(list(payment_service.get_available_plans())[2], "gp_growth")

    def test_picking_a_plan_creates_pending_growth_order(self):
        _turn_on()
        reply, client = self._pick("3")
        self.assertEqual(self.session.state, WaBotSession.STATE_AWAITING_PAYMENT)
        self.assertIn("https://rzp.io/gp", reply)

        sub = AgentSubscription.objects.get(razorpay_order_id="plink_gp1")
        self.assertEqual(sub.growth_plan, "gp_growth")
        self.assertEqual(sub.selected_plan, "Growth Plan (Professional)")
        self.assertEqual(sub.registration_amount, Decimal("58999"))
        self.assertEqual(sub.agent.plan_type, "professional")
        self.assertEqual(client.payment_link.create.call_args[0][0]["amount"], 5899900)

    def test_plan_picked_by_name(self):
        _turn_on()
        self._pick("legacy")
        sub = AgentSubscription.objects.get(razorpay_order_id="plink_gp1")
        self.assertEqual(
            (sub.growth_plan, sub.agent.plan_type), ("gp_legacy", "professional")
        )

    def test_switched_off_plan_is_rejected(self):
        _turn_on(gp_growth={"active": False})
        self.assertNotIn("gp_growth", payment_service.get_available_plans())
        info = payment_service.create_plan_payment_link(self.session, "gp_growth")
        self.assertEqual(info, {"success": False, "error": "plan_unavailable"})
        self.assertFalse(AgentSubscription.objects.exists())

    def test_plan_switched_off_after_menu_reshows_menu(self):
        _turn_on()
        payment_service.format_plan_selection_message()
        _turn_on(
            gp_starter={"active": False}
        )  # "1" is now Professional; "5" no longer exists
        reply, client = self._pick("5")
        self.assertEqual(self.session.state, WaBotSession.STATE_ASK_PLAN)
        self.assertIn("Invalid option", reply)
        client.payment_link.create.assert_not_called()

    def test_classic_slug_not_sold_while_growth_live(self):
        _turn_on()
        info = payment_service.create_plan_payment_link(self.session, "starter")
        self.assertEqual(info["error"], "plan_unavailable")

    @patch("apps.wa_agent_bot.services.payment_service.queue_invoice_and_welcome")
    def test_activation_uses_base_tier_and_supersedes_old_rows(self, _queue):
        _turn_on()
        self._pick("3")
        sub = AgentSubscription.objects.get(razorpay_order_id="plink_gp1")
        agent = sub.agent
        old = AgentSubscription.objects.create(
            agent=agent,
            selected_plan="Starter",
            registration_amount=1179,
            payment_status="completed",
            status="active",
        )
        agent.plan_type = (
            "starter"  # e.g. a later plan switch before this order was paid
        )
        agent.save()
        ok, _ = payment_service.activate_agent_subscription_after_payment(
            sub.id, "pay_x"
        )
        self.assertTrue(ok)
        sub.refresh_from_db()
        agent.refresh_from_db()
        old.refresh_from_db()
        self.assertEqual((sub.payment_status, sub.status), ("completed", "active"))
        self.assertEqual(agent.plan_type, "professional")
        self.assertEqual(old.status, "inactive")
        self.assertEqual((sub.expires_at - sub.starts_at).days, 365)

    def test_switched_off_globally_keeps_classic_menu(self):
        c = gp.default_config()  # enabled False
        gp.save_config(c)
        self.assertEqual(
            set(payment_service.get_available_plans()), {"starter", "professional"}
        )
        menu = payment_service.format_plan_selection_message()
        self.assertIn("Choose Your Membership Plan", menu)
        self.assertIn("Reply with *1* or *2*", menu)
        self._pick("2")
        sub = AgentSubscription.objects.get(razorpay_order_id="plink_gp1")
        self.assertIsNone(sub.growth_plan)
        self.assertEqual(sub.agent.plan_type, "professional")


class LiafiGrowthPlanTests(TestCase):
    """LIAFI offers Starter..Legacy (no Limited Edition) and pre-selects Professional ₹14,999."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()  # SiteSetting values are cached; start each test from "growth off"

    def test_menu_has_four_plans_cheapest_first(self):
        from apps.wa_agent_bot.services import liafi_flow

        _turn_on()
        keys = [p["key"] for p in liafi_flow._plans_by_price()]
        self.assertEqual(keys, ["gp_starter", "gp_professional", "gp_growth", "gp_legacy"])
        self.assertEqual(liafi_flow._default_plan(liafi_flow._plans_by_price())["key"], "gp_professional")

    def test_default_falls_back_when_professional_is_off(self):
        from apps.wa_agent_bot.services import liafi_flow

        _turn_on(gp_professional={"active": False})
        self.assertEqual(liafi_flow._default_plan(liafi_flow._plans_by_price())["key"], "gp_starter")

    def test_classic_order_unchanged_when_growth_off(self):
        from apps.wa_agent_bot.services import liafi_flow

        keys = [p["key"] for p in liafi_flow._plans_by_price()]
        self.assertEqual(keys, ["professional", "starter"])

    def test_reserve_profile_links_professional_and_menu_marks_it(self):
        from apps.wa_agent_bot.services import liafi_flow

        _turn_on()
        session = WaBotSession.objects.create(
            phone_number="919811100009",
            registration_data={"liafi": {}, "plan_name": "Professional"},
        )
        with patch.object(payment_service, "create_plan_payment_link",
                          return_value={"error": "plan_unavailable"}) as create:
            liafi_flow._reserve_profile(session, "en")
        self.assertEqual(create.call_args.args[1], "gp_professional")
        menu = str(liafi_flow._plan_menu("en", session))
        self.assertIn("Professional* — ₹17,699 ✅", menu)
        self.assertNotIn("Limited", menu)
