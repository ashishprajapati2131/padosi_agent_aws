"""Insurance-portal onboarding sells Digital Growth Plans only while they are live;
the classic Starter / Professional prices stay unchanged."""

import datetime
from unittest import mock

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.admin_panel.models.users import User as LaravelUser
from apps.agents.models import Agent, AgentSubscription
from apps.agents.services import growth_plans as gp
from apps.agents.services.feature_unlock import PLAN_LABELS
from apps.insurance.models import InsuranceBulkOrder, InsuranceProfile
from apps.insurance.views.agents import fulfil_insurance_bulk_order


def _set_live(enabled):
    c = gp.default_config()
    c["enabled"] = enabled
    gp.save_config(c)


def _form(email, plan_type):
    return {
        "fullname": "GP Agent",
        "email": email,
        "mobile": "9000000888",
        "plan_type": plan_type,
        "agent_pincode": "411001",
        "state": "MH",
    }


@override_settings(
    ALLOWED_HOSTS=["testserver", "localhost"],
    RAZORPAY_KEY="rzp_test_k",
    RAZORPAY_SECRET="s",
)
class InsuranceGrowthPlanTests(TestCase):
    def setUp(self):
        self.manager = User.objects.create_user("ins.gp", "ins.gp@example.com", "x")
        InsuranceProfile.objects.create(user=self.manager, insurance_sub_role="manager")
        self.client.force_login(self.manager)

    def _sub(self, email):
        agent = Agent.objects.get(email=email)
        return agent, AgentSubscription.objects.get(agent=agent)

    def _offline_checkout(self):
        return self.client.post(
            reverse("insurance:checkout_cart"),
            {
                "payment_type": "offline",
                "payment_method": "NEFT",
                "payment_reference": "UTR123",
                "payment_recorded_at": (
                    datetime.date.today() - datetime.timedelta(days=1)
                ).isoformat(),
            },
        )

    def test_store_growth_plan(self):
        _set_live(True)
        plan = gp.checkout_plan("gp_growth")
        self.client.post(
            reverse("insurance:agents_store"), _form("gp1@example.com", "gp_growth")
        )
        agent, sub = self._sub("gp1@example.com")
        self.assertEqual(agent.plan_type, "professional")
        self.assertEqual(sub.growth_plan, "gp_growth")
        self.assertEqual(sub.selected_plan, "Growth Plan (Professional)")
        self.assertEqual(float(sub.registration_amount), plan["total"])
        self.assertTrue(sub.razorpay_order_id.startswith("INSURANCE_MANUAL_"))

    def test_store_switched_off_growth_plan_rejected(self):
        _set_live(False)
        resp = self.client.post(
            reverse("insurance:agents_store"), _form("gp2@example.com", "gp_growth")
        )
        self.assertRedirects(
            resp, reverse("insurance:agents_create"), fetch_redirect_response=False
        )
        self.assertFalse(Agent.objects.filter(email="gp2@example.com").exists())
        self.assertFalse(User.objects.filter(email="gp2@example.com").exists())

    def test_add_to_cart_switched_off_rejected(self):
        _set_live(False)
        resp = self.client.post(
            reverse("insurance:add_to_cart"), _form("gp3@example.com", "gp_legacy")
        )
        self.assertEqual(resp.status_code, 422)
        self.assertFalse(self.client.session.get("insurance_bulk_cart"))

    def test_cart_offline_keeps_growth_plan(self):
        _set_live(True)
        plan = gp.checkout_plan("gp_legacy")
        resp = self.client.post(
            reverse("insurance:add_to_cart"), _form("gp4@example.com", "gp_legacy")
        )
        item = resp.json()["cart"][0]
        self.assertEqual(item["growth_plan"], "gp_legacy")
        self.assertEqual(item["amount"], plan["total"])
        self.assertEqual(item["plan_type"], "professional")

        resp = self._offline_checkout()
        self.assertEqual(resp.status_code, 200, resp.content)
        agent, sub = self._sub("gp4@example.com")
        self.assertEqual(agent.plan_type, "professional")
        self.assertEqual(sub.growth_plan, "gp_legacy")
        self.assertEqual(sub.selected_plan, "Legacy Plan (Professional)")
        self.assertEqual(float(sub.registration_amount), plan["total"])
        self.assertEqual(sub.payment_status, "completed")

    def test_cart_checkout_rejects_plan_switched_off_since(self):
        _set_live(True)
        self.client.post(
            reverse("insurance:add_to_cart"), _form("gp5@example.com", "gp_growth")
        )
        _set_live(False)
        resp = self._offline_checkout()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("no longer on sale", resp.json()["message"])
        self.assertFalse(Agent.objects.filter(email="gp5@example.com").exists())

        resp = self.client.post(reverse("insurance:checkout_online_start"))
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(InsuranceBulkOrder.objects.exists())

    def test_cart_checkout_uses_current_price(self):
        _set_live(True)
        self.client.post(
            reverse("insurance:add_to_cart"), _form("gp6@example.com", "gp_growth")
        )
        c = gp.get_config()
        c["plans"]["gp_growth"]["price"] = 60000
        gp.save_config(c)
        self.assertEqual(self._offline_checkout().status_code, 200)
        _agent, sub = self._sub("gp6@example.com")
        self.assertEqual(
            float(sub.registration_amount), gp.checkout_plan("gp_growth")["total"]
        )

    @mock.patch("apps.insurance.views.agents.razorpay")
    def test_bulk_fulfilment_keeps_growth_plan(self, _rzp):
        LaravelUser.objects.get_or_create(
            id=self.manager.id,
            defaults={
                "fullname": "m",
                "email": self.manager.email,
                "password": "x",
                "role": "insurance",
                "status": "active",
            },
        )
        _set_live(True)
        total = gp.checkout_plan("gp_limited")["total"]
        item = dict(
            _form("gp7@example.com", "professional"),
            amount=total,
            growth_plan="gp_limited",
            plan_label="Limited Edition",
        )
        InsuranceBulkOrder.objects.create(
            razorpay_order_id="order_GP1",
            created_by=self.manager,
            company_id=self.manager.id,
            cart=[item],
            amount_paise=total * 100,
        )
        _set_live(False)  # switched off after payment: the paid order still fulfils
        payment = {
            "id": "pay_GP1",
            "order_id": "order_GP1",
            "amount": total * 100,
            "status": "captured",
            "currency": "INR",
        }
        _order, fulfilled = fulfil_insurance_bulk_order(
            "order_GP1", "pay_GP1", payment, "sig"
        )
        self.assertTrue(fulfilled)
        agent, sub = self._sub("gp7@example.com")
        self.assertEqual(agent.plan_type, "professional")
        self.assertEqual(sub.growth_plan, "gp_limited")
        self.assertEqual(sub.selected_plan, "Limited Edition Plan (Professional)")
        self.assertEqual(float(sub.registration_amount), total)

    def test_classic_plans_unchanged_when_live(self):
        _set_live(True)
        for email, plan_type, amount, label in (
            ("c1@example.com", "basic", 2359, PLAN_LABELS["starter"]),
            ("c2@example.com", "professional", 8258, PLAN_LABELS["professional"]),
        ):
            self.client.post(reverse("insurance:agents_store"), _form(email, plan_type))
            agent, sub = self._sub(email)
            self.assertEqual(agent.plan_type, plan_type)
            self.assertEqual(float(sub.registration_amount), amount)
            self.assertEqual(sub.selected_plan, label)
            self.assertIsNone(sub.growth_plan)

    def test_create_page_shows_growth_plans_only_when_live(self):
        _set_live(False)
        html = self.client.get(reverse("insurance:agents_create")).content.decode()
        self.assertNotIn("gp_growth", html)
        self.assertIn('value="professional"', html)
        _set_live(True)
        html = self.client.get(reverse("insurance:agents_create")).content.decode()
        self.assertIn('id="single_plan_gp_growth"', html)
        self.assertIn('id="bulk_plan_gp_growth"', html)
        self.assertIn(gp.checkout_plan("gp_growth")["total_inr"], html)

    def test_cart_values_cannot_break_out_of_the_script_tag(self):
        session = self.client.session
        session["insurance_bulk_cart"] = [{
            "fullname": "</script><script>alert(1)</script>", "email": "x'+alert(1)+'@e.com",
            "mobile": "9000000000", "agent_pincode": "380001", "state": "<img src=x onerror=alert(1)>",
            "plan_type": "basic", "amount": 2359,
        }]
        session.save()
        html = self.client.get(reverse("insurance:agents_create")).content.decode()
        self.assertNotIn("</script><script>alert(1)", html)
        self.assertNotIn("<img src=x onerror", html)
        self.assertIn("\u003C/script\u003E", html)


class RepriceCartEscapingTests(TestCase):
    def test_off_sale_message_escapes_the_cart_email(self):
        """The message is shown with SweetAlert, which renders HTML: a crafted email must not run."""
        from apps.insurance.views.agents import _reprice_cart

        cart = [{"growth_plan": "gp_growth", "email": "<img src=x onerror=alert(1)>@x.in"}]
        with mock.patch.object(gp, "checkout_plan", return_value=None):
            msg = _reprice_cart(cart)
        self.assertNotIn("<img", msg)
        self.assertIn("&lt;img", msg)
