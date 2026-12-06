"""App free signup: POST /api/v1/agents/register (free "Digital ID Only" plan, no OTP)."""
import json

from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User as DjangoUser
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from pydantic import ValidationError

from apps.agents.models import Agent, AgentProfile, AgentSubscription
from apps.agents.services import growth_plans as gp
from apps.agents.services.account_auth import (
    agent_can_access_dashboard,
    create_or_link_django_user,
    verify_agent_password,
)
from apps.agents.services.free_signup import FreeSignupError, register_free_agent
from apps.home.models.pincode import Pincode

EMAIL = "app.agent@example.com"
MOBILE = "9876543212"
PASSWORD = "Own@Pass123"


def _fields(**overrides):
    data = {
        "fullname": "App Agent",
        "email": EMAIL,
        "mobile": MOBILE,
        "pincode": "380001",
        "segments": ["life"],
        "password": PASSWORD,
    }
    data.update(overrides)
    return data


def _turn_on(free_active=True):
    config = gp.default_config()
    config["enabled"] = True
    config["plans"][gp.FREE_SLUG]["active"] = free_active
    gp.save_config(config)


@patch("apps.agents.views.registration.queue_invoice_and_welcome")
class FreeSignupServiceTests(TestCase):
    def setUp(self):
        cache.clear()
        Pincode.objects.create(
            pincode="380001",
            office_name="Ahmedabad GPO",
            district="Ahmedabad",
            state="Gujarat",
            latitude="23.02250000",
            longitude="72.57140000",
        )
        _turn_on()

    def _refused(self, **overrides):
        with self.assertRaises(FreeSignupError) as ctx:
            register_free_agent(**_fields(**overrides))
        return ctx.exception

    def test_new_signup_gets_the_free_plan_and_own_password(self, queue):
        agent = register_free_agent(**_fields())
        agent.refresh_from_db()
        self.assertEqual(agent.status, "pending_approval")
        self.assertEqual(agent.plan_type, "free_trial")
        self.assertIsNone(agent.trial_ends_at)
        sub = AgentSubscription.objects.get(agent=agent)
        self.assertEqual((sub.payment_status, sub.status), ("completed", "active"))
        self.assertEqual((sub.growth_plan, sub.registration_amount), (gp.FREE_SLUG, 0))
        self.assertIsNone(sub.expires_at)  # free forever
        self.assertTrue(gp.holds_free_plan(agent))
        self.assertTrue(agent_can_access_dashboard(agent))
        self.assertEqual(AgentProfile.objects.get(agent=agent).state, "Gujarat")
        self.assertTrue(verify_agent_password(EMAIL, PASSWORD)[0])
        self.assertFalse(
            verify_agent_password(EMAIL, MOBILE)[0]
        )  # not the website default
        self.assertEqual(DjangoUser.objects.get(email=EMAIL).pk, agent.user_id)
        queue.assert_called_once_with(agent.id, sub.id)

    def test_closed_while_the_free_plan_is_off(self, queue):
        _turn_on(free_active=False)
        self.assertEqual(self._refused().status, 403)
        self.assertFalse(Agent.objects.exists())

    def test_staff_or_partner_email_is_refused(self, queue):
        DjangoUser.objects.create_user(username="staff", email=EMAIL, is_staff=True)
        err = self._refused()
        self.assertEqual((err.status, err.field), (422, "email"))
        self.assertFalse(Agent.objects.exists())

    def test_unknown_pincode_is_refused(self, queue):
        with patch(
            "apps.agents.views.registration._resolve_registration_pincode",
            return_value=None,
        ):
            err = self._refused(pincode="999999")
        self.assertEqual((err.status, err.field), (422, "pincode"))

    def test_mobile_of_another_agent_is_refused(self, queue):
        Agent.objects.create(
            fullname="Other", email="other@example.com", mobile=MOBILE, status="active"
        )
        err = self._refused()
        self.assertEqual((err.status, err.field), (422, "mobile"))

    def test_registered_agent_is_told_to_log_in(self, queue):
        Agent.objects.create(
            fullname="Paid", email=EMAIL, mobile=MOBILE, status="active"
        )
        self.assertEqual(self._refused().status, 409)
        Agent.objects.filter(email=EMAIL).update(status="suspended")
        self.assertEqual(self._refused().status, 403)
        self.assertFalse(AgentSubscription.objects.exists())

    def test_unpaid_signup_without_password_continues_only_with_its_mobile(self, queue):
        started = Agent.objects.create(
            fullname="Started", email=EMAIL, mobile=MOBILE, status="pending_payment"
        )
        err = self._refused(mobile="9123456780")
        self.assertEqual((err.status, err.field), (409, "mobile"))

        agent = register_free_agent(**_fields())
        self.assertEqual(agent.pk, started.pk)
        self.assertEqual(Agent.objects.count(), 1)
        agent.refresh_from_db()
        self.assertEqual(agent.status, "pending_approval")
        self.assertTrue(verify_agent_password(EMAIL, PASSWORD)[0])

    def test_unpaid_signup_with_a_password_needs_that_password(self, queue):
        started = Agent.objects.create(
            fullname="Started", email=EMAIL, mobile=MOBILE, status="pending_payment"
        )
        create_or_link_django_user(started, plain_password="Old@Pass123")
        err = self._refused()
        self.assertEqual((err.status, err.field), (409, "password"))

        agent = register_free_agent(**_fields(password="Old@Pass123"))
        self.assertEqual(agent.pk, started.pk)
        self.assertTrue(gp.holds_free_plan(agent))

    def test_a_signup_already_running_for_the_email_waits(self, queue):
        cache.add(f"app_free_signup_{EMAIL}", 1, 60)
        self.assertEqual(self._refused().status, 409)
        self.assertFalse(Agent.objects.exists())


class FreeSignupRouteTests(TransactionTestCase):
    """The FastAPI route end to end: real Django signup, SQLAlchemy token side mocked.

    TransactionTestCase: the route runs in a worker thread with its own DB connection.
    """

    def setUp(self):
        from fastapi.testclient import TestClient

        from fastapi_app.database import get_db
        from fastapi_app.main import app

        cache.clear()
        Pincode.objects.create(
            pincode="380001",
            office_name="Ahmedabad GPO",
            district="Ahmedabad",
            state="Gujarat",
            latitude="23.02250000",
            longitude="72.57140000",
        )
        _turn_on()
        app.dependency_overrides[get_db] = lambda: MagicMock()
        self.addCleanup(app.dependency_overrides.clear)
        self.api = TestClient(app)
        for target in (
            "django.db.close_old_connections",
            "apps.agents.views.registration.queue_invoice_and_welcome",
        ):
            patcher = patch(target)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _post(self, **overrides):
        users = MagicMock()
        users.get_by_email.return_value = MagicMock(email=EMAIL, role="agent", id=7)
        with (
            patch(
                "fastapi_app.services.free_signup_service.UserRepository",
                return_value=users,
            ),
            patch(
                "fastapi_app.services.free_signup_service.generate_and_register_token",
                return_value="tok",
            ),
        ):
            return self.api.post("/v1/agents/register", json=_fields(**overrides))

    def test_signup_returns_a_login_token(self):
        r = self._post(email="App.Agent@Example.com", mobile="+91 98765 43212")
        self.assertEqual(r.status_code, 201, r.text)
        body = r.json()
        self.assertEqual((body["success"], body["access_token"]), (True, "tok"))
        self.assertEqual(body["agent_status"], "pending_approval")
        agent = Agent.objects.get(email=EMAIL)  # stored lower-case, mobile cleaned
        self.assertEqual(agent.mobile, MOBILE)

    def test_a_paid_plan_request_makes_no_account(self):
        r = self._post(plan_type="professional", growth_plan="gp_growth")
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(set(r.json()["errors"]), {"plan_type", "growth_plan"})
        self.assertFalse(Agent.objects.exists())
        self.assertFalse(AgentSubscription.objects.exists())

    def test_bad_fields_come_back_per_field(self):
        r = self._post(mobile="12345", password="weak", segments=["crypto"])
        self.assertEqual(r.status_code, 422, r.text)
        self.assertEqual(set(r.json()["errors"]), {"mobile", "password", "segments"})
        self.assertFalse(Agent.objects.exists())

    def test_refusal_keeps_the_same_shape(self):
        Agent.objects.create(
            fullname="Paid", email=EMAIL, mobile=MOBILE, status="active"
        )
        r = self._post()
        self.assertEqual(r.status_code, 409, r.text)
        self.assertEqual(r.json()["errors"], {"email": [r.json()["message"]]})


class FreeSignupApiLayerTests(SimpleTestCase):
    def setUp(self):
        cache.clear()

    def _register(self, ip="198.51.100.9", token="tok", **side):
        from fastapi_app.schemas.free_signup import FreeSignupRequest
        from fastapi_app.services.free_signup_service import FreeSignupService

        users = MagicMock()
        users.get_by_email.return_value = MagicMock(email=EMAIL, role="agent", id=7)
        with (
            patch("fastapi_app.utils.client_ip.get_client_ip", return_value=ip),
            patch("django.db.close_old_connections"),
            patch("apps.agents.services.free_signup.register_free_agent", **side),
            patch(
                "fastapi_app.services.free_signup_service.UserRepository",
                return_value=users,
            ),
            patch(
                "fastapi_app.services.free_signup_service.generate_and_register_token",
                return_value=token,
                side_effect=None if token else RuntimeError("db down"),
            ),
        ):
            resp = FreeSignupService(MagicMock()).register(
                FreeSignupRequest(**_fields()), MagicMock()
            )
        return resp.status_code, json.loads(resp.body)

    def test_attempts_per_ip_are_limited(self):
        refuse = {"side_effect": FreeSignupError("no", status=409)}
        for _ in range(10):
            self.assertEqual(self._register(**refuse)[0], 409)
        self.assertEqual(self._register(**refuse)[0], 429)
        self.assertEqual(self._register(ip="198.51.100.10", **refuse)[0], 409)

    def test_account_made_but_no_token_sends_the_app_to_login(self):
        code, body = self._register(
            token=None, return_value=MagicMock(status="pending_approval")
        )
        self.assertEqual(code, 201)
        self.assertIsNone(body["access_token"])
        self.assertIn("log in", body["message"])

    def test_unexpected_error_is_a_friendly_500(self):
        code, body = self._register(side_effect=RuntimeError("boom"))
        self.assertEqual(code, 500)
        self.assertNotIn("boom", body["message"])

    def test_request_cleans_input(self):
        from fastapi_app.schemas.free_signup import FreeSignupRequest

        req = FreeSignupRequest(
            **_fields(
                fullname="  App   Agent ",
                mobile="09876543212",
                segments=["Life", "life", "motor"],
            )
        )
        self.assertEqual(
            (req.fullname, req.mobile, req.segments),
            ("App Agent", MOBILE, ["life", "motor"]),
        )
        for bad in (
            {"fullname": "<b>"},
            {"pincode": "012345"},
            {"segments": []},
            {"password": "nouppercase1!"},
        ):
            with self.assertRaises(ValidationError):
                FreeSignupRequest(**_fields(**bad))


class WelcomeEmailPasswordTests(TestCase):
    def _welcome_password(self, agent):
        from apps.agents.services.post_payment import fulfill_invoice_and_welcome

        sub = AgentSubscription.objects.create(
            agent=agent, selected_plan="Digital ID Only (Free)", registration_amount=0
        )
        with (
            patch(
                "apps.agents.services.invoice.invoice_service.generate_from_subscription",
                return_value=None,
            ),
            patch(
                "apps.agents.services.brevo.email_service.send_welcome",
                return_value=True,
            ) as send,
        ):
            fulfill_invoice_and_welcome(agent, sub)
        return send.call_args.kwargs["temp_password"]

    def test_mobile_is_sent_only_while_it_is_the_password(self):
        agent = Agent.objects.create(
            fullname="Web Agent", email=EMAIL, mobile=MOBILE, status="active"
        )
        create_or_link_django_user(agent)  # website default: the mobile
        self.assertEqual(self._welcome_password(agent), MOBILE)
        create_or_link_django_user(agent, plain_password=PASSWORD)
        self.assertEqual(self._welcome_password(agent), "")

    def test_email_without_a_password_shows_no_temporary_one(self):
        from apps.agents.services.brevo import _build_welcome_html

        self.assertIn(
            "Temporary Password", _build_welcome_html("A", EMAIL, MOBILE, "Plan")
        )
        html = _build_welcome_html("A", EMAIL, "", "Plan")
        self.assertNotIn("Temporary Password", html)
        self.assertIn("The password you chose", html)
