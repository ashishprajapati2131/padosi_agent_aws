"""Artha AI agents: self-hire purchase, sales ticket, growth plan auto-hire, outbox retries, sync.

The Artha client is always mocked (apps.agents.services.artha_client functions).
"""

import datetime
import json
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.admin_panel.models import ContactSubmission
from apps.agents.models import (
    Agent,
    AgentSubscription,
    AiAgentOrder,
    ArthaAgentHire,
    ArthaCustomerLink,
)
from apps.agents.services import ai_agents, artha_client
from apps.agents.services import growth_plans as gp
from apps.agents.services.artha_client import ArthaError
from apps.agents.services.artha_keys import unseal
from apps.home.models import SiteSetting

CLIENT = "apps.agents.services.artha_client"
CATALOG = {
    "catalog": None,  # nothing saved: Padosi must use the prices in force
    "effective": {
        "setupFee": 0,
        "agents": [
            {"id": "sales", "monthlyPrice": 3000},
            {"id": "team", "monthlyPrice": 10000},
        ],
        "plans": [
            {"label": "Monthly", "days": 30, "discountPct": 0},
            {"label": "Annual", "days": 365, "discountPct": 20},
        ],
    }
}
HIRE_VIEW = {
    "id": "11111111-1111-1111-1111-111111111111",
    "status": "active",
    "startsAt": "2026-12-02T00:00:00.000Z",
    "endsAt": "2027-01-01T00:00:00.000Z",
}


def _flag(on):
    SiteSetting.set_value("ai_agents_self_hire", "1" if on else "0", "general")


def _make_agent(email="ai@example.com", mobile="9000000111"):
    user = User.objects.create_user(email, email, "x")
    agent = Agent.objects.create(
        user=user,
        fullname="Asha Agent",
        email=email,
        mobile=mobile,
        status="active",
        plan_type="professional",
    )
    return user, agent


class _Base(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.agent = _make_agent()
        self.client.force_login(self.user)


@override_settings(ALLOWED_HOSTS=["testserver", "localhost"])
class SelfHirePurchaseTests(_Base):
    def _buy(self, agent="arjun", days=30):
        with (
            patch(f"{CLIENT}.public_catalog", return_value=CATALOG),
            patch(
                "apps.agents.services.razorpay_checkout.create_checkout_order",
                return_value=("order_AIAG00000001", False),
            ) as create,
        ):
            resp = self.client.post(
                "/agent/ai-agents/buy/",
                data=json.dumps({"agent": agent, "days": days}),
                content_type="application/json",
            )
        return resp, create

    def _payment(self, amount):
        return {
            "id": "pay_AIAG00000001",
            "order_id": "order_AIAG00000001",
            "amount": amount,
            "status": "captured",
        }

    def test_flag_off_blocks_buying(self):
        _flag(False)
        resp, create = self._buy()
        self.assertEqual(resp.status_code, 403)
        create.assert_not_called()
        self.assertFalse(AiAgentOrder.objects.exists())

    def test_price_comes_from_catalog_and_unknown_plan_is_refused(self):
        _flag(True)
        resp, _ = self._buy(days=7)
        self.assertEqual(resp.status_code, 400)
        resp, create = self._buy(days=365)
        self.assertTrue(resp.json()["success"])
        # 3000/month * 365/30 * 0.8 = 29200 (rounded to ₹10) + 18% GST
        _gst, total = gp.gst_total(29200)
        self.assertEqual(create.call_args.args[0], total * 100)
        self.assertTrue(create.call_args.args[1].startswith("aiag_"))
        order = AiAgentOrder.objects.get()
        self.assertEqual(
            (order.agent, order.artha_agent_id, order.days, order.amount_paise),
            (self.agent, "sales", 365, total * 100),
        )

    @patch("apps.agents.services.ai_agents._start")
    def test_purchase_fulfils_once_and_hires_once(self, start):
        _flag(True)
        self._buy()
        order = AiAgentOrder.objects.get()
        with self.captureOnCommitCallbacks(execute=True):
            _, fulfilled = ai_agents.fulfil_ai_agent_order(
                order.razorpay_order_id,
                "pay_AIAG00000001",
                payment=self._payment(order.amount_paise),
            )
        self.assertTrue(fulfilled)
        with self.captureOnCommitCallbacks(execute=True):
            _, again = ai_agents.fulfil_ai_agent_order(
                order.razorpay_order_id,
                "pay_AIAG00000001",
                payment=self._payment(order.amount_paise),
            )
        self.assertFalse(again)
        hire = ArthaAgentHire.objects.get()
        self.assertEqual(
            (hire.source, hire.request_id, hire.order, hire.status),
            ("purchase", f"order-{order.pk}", order, "pending"),
        )
        start.assert_called_once_with(hire.pk)

        with (
            patch(f"{CLIENT}.find_customer", return_value=None),
            patch(
                f"{CLIENT}.create_customer", return_value={"businessId": "cust-1"}
            ) as create_customer,
            patch(
                f"{CLIENT}.create_hire", return_value={"hire": HIRE_VIEW, "apiKey": "k"}
            ) as create_hire,
        ):
            ai_agents.process_hire(hire)
            ai_agents.process_hire(hire)  # already active: nothing sent again
        create_customer.assert_called_once_with(
            "Asha Agent", f"padosi-agent-{self.agent.pk}"
        )
        create_hire.assert_called_once_with(
            "cust-1", "sales", 30, f"order-{order.pk}", None, "purchase"
        )
        hire.refresh_from_db()
        self.assertEqual((hire.status, hire.artha_hire_id), ("active", HIRE_VIEW["id"]))
        self.assertEqual(hire.ends_at.year, 2027)
        # The agent's own key is kept, but never in plain text.
        self.assertNotEqual(hire.api_key_enc, "k")
        self.assertEqual(unseal(hire.api_key_enc), "k")
        self.assertEqual(
            ArthaCustomerLink.objects.get(agent=self.agent).artha_customer_id, "cust-1"
        )

    @patch("apps.agents.services.ai_agents._start")
    def test_webhook_fulfils_ai_agent_order(self, _start):
        _flag(True)
        self._buy()
        order = AiAgentOrder.objects.get()
        body = json.dumps(
            {
                "event": "payment.captured",
                "payload": {"payment": {"entity": self._payment(order.amount_paise)}},
            }
        )
        with (
            patch(
                "apps.agents.views.registration.razorpay_client",
                return_value=MagicMock(),
            ),
            patch(
                "apps.agents.views.registration.razorpay_webhook_secret",
                return_value="whsec",
            ),
        ):
            for _ in range(2):  # Razorpay re-delivers
                resp = self.client.post(
                    "/razorpay-webhook/",
                    data=body,
                    content_type="application/json",
                    HTTP_X_RAZORPAY_SIGNATURE="sig",
                )
                self.assertEqual(resp.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "paid")
        self.assertEqual(ArthaAgentHire.objects.count(), 1)

    @patch("apps.agents.services.ai_agents._start")
    def test_amount_mismatch_is_rejected_without_hire(self, _start):
        _flag(True)
        self._buy()
        order = AiAgentOrder.objects.get()
        with self.assertRaises(ai_agents.AiAgentPaymentRejected):
            ai_agents.fulfil_ai_agent_order(
                order.razorpay_order_id, "pay_AIAG00000001", payment=self._payment(100)
            )
        with self.assertRaises(
            ai_agents.AiAgentPaymentRejected
        ):  # payment of another order
            ai_agents.fulfil_ai_agent_order(
                order.razorpay_order_id,
                "pay_AIAG00000001",
                payment=dict(self._payment(order.amount_paise), order_id="order_OTHER"),
            )
        self.assertFalse(ArthaAgentHire.objects.exists())

    def test_verify_refuses_another_agents_order(self):
        _other_user, other = _make_agent("other@example.com", "9000000222")
        AiAgentOrder.objects.create(
            razorpay_order_id="order_NOTMINE0001",
            agent=other,
            artha_agent_id="sales",
            days=30,
            amount_paise=100,
        )
        resp = self.client.post(
            "/agent/ai-agents/verify/",
            data=json.dumps(
                {
                    "razorpay_order_id": "order_NOTMINE0001",
                    "razorpay_payment_id": "pay_X",
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 404)


class SalesTicketTests(_Base):
    def test_request_creates_ticket_for_sales_team(self):
        _flag(False)
        resp = self.client.post(
            "/agent/ai-agents/request/",
            data=json.dumps(
                {
                    "agent": "Arjun - Sales Lead Generation",
                    "name": "Asha",
                    "mobile": "9876543210",
                    "time": "Evening (4 - 8 pm)",
                    "note": "Need leads",
                }
            ),
            content_type="application/json",
        )
        self.assertTrue(resp.json()["success"])
        ticket = ContactSubmission.objects.get()
        self.assertEqual(ticket.subject, "AI Agent: Arjun - Sales Lead Generation")
        self.assertEqual(
            (ticket.agent_id, ticket.mobile, ticket.email),
            (self.agent.pk, "9876543210", self.agent.email),
        )
        self.assertIn("Need leads", ticket.message)

    def test_bad_mobile_is_rejected(self):
        resp = self.client.post(
            "/agent/ai-agents/request/",
            data=json.dumps({"agent": "Arjun", "name": "Asha", "mobile": "12345"}),
            content_type="application/json",
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(ContactSubmission.objects.exists())

    def test_artha_down_means_no_prices_so_request_instead(self):
        _flag(True)
        with patch(f"{CLIENT}.public_catalog", side_effect=ArthaError("down")):
            self.assertEqual(ai_agents.price_options("sales"), [])
        resp = self.client.post("/agent/ai-agents/buy/", data=json.dumps({"agent": "arjun", "days": 30}),
                                content_type="application/json")
        self.assertEqual(resp.status_code, 400)  # served from the 60 s cache, Artha not asked again

    def test_dashboard_tab_shows_request_or_buy_per_flag(self):
        from apps.agents.views.dashboard_common import ai_agents_context

        _flag(False)
        ctx = ai_agents_context(self.agent)
        self.assertFalse(ctx["ai_self_hire"])
        self.assertEqual(ctx["ai_agents_catalog"][0]["prices"], [])
        _flag(True)
        with patch(f"{CLIENT}.public_catalog", return_value=CATALOG):
            ctx = ai_agents_context(self.agent)
        arjun = next(r for r in ctx["ai_agents_catalog"] if r["key"] == "arjun")
        self.assertEqual([o["days"] for o in arjun["prices"]], [30, 365])
        self.assertTrue(ctx["ai_self_hire"])


    def test_hired_agents_open_their_desks_without_the_ticket_flow(self):
        import datetime

        from django.template.loader import render_to_string

        from apps.agents.models import ArthaAgentHire
        from apps.agents.views.dashboard_common import ai_agents_context

        _flag(False)
        ends = datetime.datetime(2026, 12, 21)
        ArthaAgentHire.objects.create(agent=self.agent, artha_agent_id="team", days=15, source="trial",
                                      status="active", ends_at=ends, request_id="t-team")
        ArthaAgentHire.objects.create(agent=self.agent, artha_agent_id="calling", days=30, source="admin",
                                      status="active", ends_at=datetime.datetime(2027, 1, 16), request_id="t-call")
        ctx = ai_agents_context(self.agent)
        cards = {r["key"]: r for r in ctx["ai_agents_catalog"]}
        self.assertEqual(cards["vaani"]["hire"].artha_agent_id, "calling")  # its own hire wins over the team
        self.assertEqual(cards["arjun"]["hire"].artha_agent_id, "team")
        self.assertTrue(cards["arjun"]["desk_url"].endswith("#desk-sales"))
        self.assertFalse(cards["kriti"]["desk_url"].endswith("#desk-google"))  # no desk of her own yet
        html = render_to_string("agents/partials/ai_agents_hire.html", {**ctx, "agent": self.agent})
        self.assertIn("Your AI team", html)
        self.assertIn('href="/agent/ai-command-center/#desk-whatsapp"', html)
        self.assertIn("Valid until 16 Jan 2027", html)
        self.assertIn("Free trial", html)
        self.assertNotIn("data-aih-hire=", html)  # no request-a-ticket button anywhere

class GrowthPlanAutoHireTests(_Base):
    @patch("apps.agents.services.ai_agents._start")
    @patch(
        "apps.agents.views.registration._is_plan_upgrade_payment", return_value=False
    )
    def test_activation_queues_one_hire_per_ai_feature(self, _upgrade, start):
        from apps.agents.views.registration import _activate_paid_subscription

        config = gp.default_config()
        config["enabled"] = True
        gp.save_config(config)
        plan = gp.PLAN_BY_SLUG[
            "gp_legacy"
        ]  # kriti, vaani 7500 min, saarthi, meera, arjun 50/day
        sub = AgentSubscription.objects.create(
            agent=self.agent,
            selected_plan=plan["order_label"],
            growth_plan="gp_legacy",
            registration_amount="1.00",
            payment_status="pending",
            status="inactive",
            razorpay_order_id="order_GPAIHIRE0001",
        )
        with self.captureOnCommitCallbacks(execute=True):
            sub, activated = _activate_paid_subscription(
                self.agent, sub, {"id": "pay_GPAIHIRE0001"}, queue_fulfilment=False
            )
        self.assertTrue(activated)
        hires = {h.artha_agent_id: h for h in ArthaAgentHire.objects.all()}
        self.assertEqual(
            set(hires), {"google", "calling", "whatsapp", "social", "sales"}
        )
        self.assertEqual(hires["calling"].limits, {"callMinutes": 7500})
        self.assertEqual(hires["sales"].limits, {"dailyLeads": 50})
        self.assertEqual(hires["sales"].request_id, f"gp-{sub.pk}-sales")
        self.assertEqual({h.source for h in hires.values()}, {"growth_plan"})
        self.assertTrue(all(364 <= h.days <= 366 for h in hires.values()))
        self.assertEqual(start.call_count, 5)

        ai_agents.growth_plan_hires(sub)  # re-run (e.g. reconcile): no duplicates
        self.assertEqual(ArthaAgentHire.objects.count(), 5)

    def test_growth_feature_reads_the_held_plan(self):
        self.assertFalse(gp.growth_feature(self.agent, "saarthi"))
        self.assertEqual(gp.growth_feature(self.agent, "arjun"), 0)
        AgentSubscription.objects.create(
            agent=self.agent,
            selected_plan="Legacy Plan (Professional)",
            growth_plan="gp_legacy",
            registration_amount="1.00",
            payment_status="completed",
            status="active",
            starts_at=datetime.datetime.now(),
            expires_at=datetime.datetime.now() + datetime.timedelta(days=30),
            razorpay_order_id="order_GPHELD00001",
        )
        self.assertEqual(gp.growth_feature(self.agent, "arjun"), 50)
        self.assertTrue(gp.growth_feature(self.agent, "saarthi"))


class OutboxRetryTests(_Base):
    def _pending(self, **kw):
        ArthaCustomerLink.objects.get_or_create(
            agent=self.agent, defaults={"artha_customer_id": "cust-1"}
        )
        return ArthaAgentHire.objects.create(
            agent=self.agent,
            artha_agent_id="sales",
            days=30,
            source="admin",
            request_id=kw.pop("request_id", "admin-1"),
            **kw,
        )

    def test_job_retries_pending_with_backoff_then_succeeds(self):
        hire = self._pending()
        with patch(f"{CLIENT}.create_hire", side_effect=ArthaError("down")) as create:
            ai_agents.retry_due_hires()
            ai_agents.retry_due_hires()  # not due yet: backoff
        self.assertEqual(create.call_count, 1)
        hire.refresh_from_db()
        self.assertEqual(
            (hire.status, hire.attempts, hire.error), ("pending", 1, "down")
        )
        self.assertGreater(hire.next_attempt_at, datetime.datetime.now())

        ArthaAgentHire.objects.filter(pk=hire.pk).update(
            next_attempt_at=datetime.datetime.now() - datetime.timedelta(minutes=1)
        )
        with patch(f"{CLIENT}.create_hire", return_value={"hire": HIRE_VIEW}) as create:
            ai_agents.retry_due_hires()
        create.assert_called_once_with("cust-1", "sales", 30, "admin-1", None, "admin")
        hire.refresh_from_db()
        self.assertEqual(
            (hire.status, hire.error, hire.next_attempt_at), ("active", "", None)
        )

    def test_gives_up_after_max_attempts(self):
        hire = self._pending(attempts=ai_agents.MAX_ATTEMPTS - 1)
        with patch(
            f"{CLIENT}.create_hire",
            side_effect=ArthaError("wallet too low", status=400),
        ):
            ai_agents.process_hire(hire)
        hire.refresh_from_db()
        self.assertEqual(hire.status, "failed")

    def test_already_active_in_artha_renews_instead(self):
        hire = self._pending()
        conflict = ArthaError(
            "already active",
            status=409,
            body={"message": "x", "hireId": HIRE_VIEW["id"]},
        )
        with (
            patch(f"{CLIENT}.create_hire", side_effect=conflict),
            patch(f"{CLIENT}.renew_hire", return_value=HIRE_VIEW) as renew,
        ):
            ai_agents.process_hire(hire)
        renew.assert_called_once_with(HIRE_VIEW["id"], days=30)  # the days this row asked for
        hire.refresh_from_db()
        self.assertEqual((hire.status, hire.artha_hire_id), ("active", HIRE_VIEW["id"]))

    def test_renew_with_lost_answer_is_not_renewed_twice(self):
        hire = self._pending()
        conflict = ArthaError(
            "already active", status=409, body={"hireId": HIRE_VIEW["id"]}
        )
        with (
            patch(f"{CLIENT}.create_hire", side_effect=conflict),
            patch(f"{CLIENT}.renew_hire", side_effect=ArthaError("timeout")) as renew,
        ):
            ai_agents.process_hire(hire)
            ArthaAgentHire.objects.filter(pk=hire.pk).update(next_attempt_at=None)
            ai_agents.process_hire(hire)
        self.assertEqual(renew.call_count, 1)
        hire.refresh_from_db()
        self.assertEqual(hire.status, "failed")
        self.assertIn("not confirmed", hire.error)

    def test_sync_pulls_status_and_finds_lost_sends(self):
        lost = self._pending(request_id="order-9")
        active = self._pending(
            request_id="admin-2",
            status="active",
            artha_hire_id="22222222-2222-2222-2222-222222222222",
        )
        items = [
            dict(HIRE_VIEW, requestId="order-9"),
            {
                "id": active.artha_hire_id,
                "status": "stopped",
                "endsAt": "2026-12-05T00:00:00.000Z",
            },
        ]
        with patch(f"{CLIENT}.list_hires", return_value=(items, 2)) as list_hires:
            ai_agents.sync_from_artha()
        self.assertIsNone(list_hires.call_args.kwargs["updated_since"])
        lost.refresh_from_db()
        active.refresh_from_db()
        self.assertEqual((lost.status, lost.artha_hire_id), ("active", HIRE_VIEW["id"]))
        self.assertEqual((active.status, active.ends_at.day), ("stopped", 5))
        with patch(f"{CLIENT}.list_hires", return_value=([], 0)) as list_hires:
            ai_agents.sync_from_artha()
        self.assertTrue(list_hires.call_args.kwargs["updated_since"])

    def test_job_is_registered(self):
        from apps.agents.services import background_jobs

        self.assertIn("artha-ai-agents-sync", [j[0] for j in background_jobs.JOBS])


class LiveStatusTests(_Base):
    @patch.dict("os.environ", {"ARTHA_PARTNER_KEY": "pk"})
    def test_usage_lines_and_whatsapp_summary_never_expose_qr(self):
        ArthaCustomerLink.objects.create(agent=self.agent, artha_customer_id="cust-1")
        ArthaAgentHire.objects.create(agent=self.agent, artha_agent_id="sales", days=30, source="admin",
                                      request_id="admin-ls", status="active", limits={"dailyLeads": 50}, artha_hire_id="h-1")
        usage = {"limits": {"dailyLeads": 50}, "used": {"dailyLeads": 12, "cycleLeads": 300}}
        sessions = [{"id": "s1", "status": "qr_ready", "qrCode": "data:image/png;base64,QQ"},
                    {"id": "s2", "status": "ready", "phone": "919800000000"}]
        with patch(f"{CLIENT}.hire_usage", return_value=usage), patch(f"{CLIENT}.whatsapp_status", return_value=sessions):
            resp = self.client.get("/agent/ai-agents/status/")
        data = resp.json()
        self.assertEqual(data["usage"]["sales"], ["Leads today: 12 / 50", "Leads this cycle: 300"])
        self.assertEqual(data["whatsapp"], {"status": "connected (919800000000)"})
        self.assertNotIn("base64", resp.content.decode())


class ArthaClientTests(TestCase):
    @patch.dict(
        "os.environ",
        {"ARTHA_BASE_URL": "http://artha.test/", "ARTHA_PARTNER_KEY": "pk_test"},
    )
    def test_sends_partner_key_and_maps_conflict(self):
        res = MagicMock(status_code=409)
        res.json.return_value = {"message": "already active", "hireId": "h1"}
        with patch(
            "apps.agents.services.artha_client._http.request", return_value=res
        ) as request:
            with self.assertRaises(ArthaError) as ctx:
                artha_client.create_hire("c1", "sales", 30, "order-1")
        self.assertEqual(
            (ctx.exception.status, ctx.exception.body["hireId"]), (409, "h1")
        )
        args, kwargs = request.call_args
        self.assertEqual(
            args, ("POST", "http://artha.test/api/ai-workforce/partner/hires")
        )
        self.assertEqual(kwargs["headers"]["X-API-Key"], "pk_test")
        self.assertEqual(kwargs["json"]["requestId"], "order-1")

    @patch.dict("os.environ", {"ARTHA_BASE_URL": "http://artha.test", "ARTHA_PARTNER_KEY": "pk_test"})
    def test_renew_sends_days_only_when_given(self):
        res = MagicMock(status_code=201)
        res.json.return_value = HIRE_VIEW
        with patch("apps.agents.services.artha_client._http.request", return_value=res) as request:
            artha_client.renew_hire("h1", days=365)
            artha_client.renew_hire("h1")
        first, second = request.call_args_list
        self.assertEqual(first.args[1], "http://artha.test/api/ai-workforce/partner/hires/h1/renew")
        self.assertEqual(first.kwargs["json"], {"days": 365})
        self.assertIsNone(second.kwargs["json"])

    @patch.dict("os.environ", {"ARTHA_BASE_URL": "http://artha.test", "ARTHA_PARTNER_KEY": "pk_test"})
    def test_free_trial_is_sent_as_admin_source(self):
        # Artha validates source as purchase|growth_plan|admin; 'trial' made every free trial a 400.
        res = MagicMock(status_code=201)
        res.json.return_value = {"hire": HIRE_VIEW}
        with patch("apps.agents.services.artha_client._http.request", return_value=res) as request:
            artha_client.create_hire("c1", "team", 15, "grant-x", source="trial")
            artha_client.create_hire("c1", "team", 15, "gp-1-team", source="growth_plan")
        self.assertEqual([c.kwargs["json"]["source"] for c in request.call_args_list], ["admin", "growth_plan"])

    @patch.dict("os.environ", {"ARTHA_BASE_URL": "http://artha.test", "ARTHA_PARTNER_KEY": "pk_test"})
    def test_repeated_timeouts_pause_calls_instead_of_holding_workers(self):
        from django.core.cache import cache
        from requests.exceptions import ConnectTimeout

        cache.clear()
        with patch("apps.agents.services.artha_client._http.request", side_effect=ConnectTimeout()) as request:
            for _ in range(4):
                with self.assertRaises(ArthaError):
                    artha_client.me()
        cache.clear()
        self.assertEqual(request.call_count, artha_client.OUTAGE_AFTER)

    @patch.dict("os.environ", {"ARTHA_PARTNER_KEY": ""})
    def test_no_key_no_call(self):
        with patch("apps.agents.services.artha_client._http.request") as request:
            with self.assertRaises(ArthaError):
                artha_client.me()
        request.assert_not_called()
