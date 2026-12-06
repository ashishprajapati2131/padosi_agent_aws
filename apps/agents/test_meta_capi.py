"""Meta Conversions API: server copies of the Pixel events (apps/agents/services/meta_capi.py)."""

import hashlib
from types import SimpleNamespace
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase, override_settings

from apps.agents.services import meta_capi
from apps.agents.views.registration_common import _meta_capi_purchase

PIXEL = "2012064996398259"


def sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


class _SyncThread:
    def __init__(self, target, args, daemon):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


@override_settings(META_PIXEL_ID=PIXEL, META_CAPI_TOKEN="tok", META_CAPI_TEST_CODE="")
@patch("apps.agents.services.meta_capi.threading.Thread", _SyncThread)
# No database here: after-commit callbacks run at once, as in autocommit.
@patch("apps.agents.services.meta_capi.transaction.on_commit", lambda func: func())
@patch(
    "apps.agents.services.meta_capi.requests.post",
    return_value=SimpleNamespace(status_code=200, text="{}"),
)
class MetaCapiTests(SimpleTestCase):
    def test_user_data_is_normalised_and_hashed(self, _post):
        request = RequestFactory().get(
            "/", HTTP_USER_AGENT="UA", REMOTE_ADDR="1.2.3.4"
        )
        request.COOKIES["_fbp"] = "fb.1.123.456"
        data = meta_capi.user_data(
            request, email=" A@B.com ", phone="+91 98765-43210", pincode="380001", external_id=7
        )
        self.assertEqual(data["em"], [sha("a@b.com")])
        self.assertEqual(data["ph"], [sha("919876543210")])
        self.assertEqual(data["zp"], [sha("380001")])
        self.assertEqual(data["country"], [sha("in")])
        self.assertEqual(data["external_id"], [sha("7")])
        self.assertEqual(data["client_user_agent"], "UA")
        self.assertEqual(data["fbp"], "fb.1.123.456")
        self.assertNotIn("fbc", data)

    def test_bad_contact_fields_are_left_out(self, _post):
        data = meta_capi.user_data(email="", phone="12345", pincode="38")
        self.assertEqual(set(data), {"country"})

    def test_send_posts_event_with_id(self, post):
        meta_capi.send("Lead", "LEAD_5", {"country": ["x"]}, {"content_name": "n"})
        post.assert_called_once()
        url = post.call_args.args[0]
        body = post.call_args.kwargs["json"]
        self.assertIn(f"/{PIXEL}/events", url)
        self.assertEqual(post.call_args.kwargs["params"], {"access_token": "tok"})
        event = body["data"][0]
        self.assertEqual((event["event_name"], event["event_id"]), ("Lead", "LEAD_5"))
        self.assertEqual(event["action_source"], "website")
        self.assertNotIn("test_event_code", body)

    def test_off_without_token_or_pixel(self, post):
        with self.settings(META_CAPI_TOKEN=""):
            meta_capi.send("Lead", "LEAD_5", {})
        with self.settings(META_PIXEL_ID=""):
            meta_capi.send("Lead", "LEAD_5", {})
        post.assert_not_called()

    def test_test_code_is_sent_when_set(self, post):
        with self.settings(META_CAPI_TEST_CODE="TEST123"):
            meta_capi.send("Lead", "LEAD_5", {})
        self.assertEqual(post.call_args.kwargs["json"]["test_event_code"], "TEST123")

    def test_network_error_never_raises(self, post):
        post.side_effect = meta_capi.requests.ConnectionError()
        meta_capi.send("Lead", "LEAD_5", {})  # logged, not raised

    def test_purchase_uses_browser_event_id_and_kind(self, post):
        agent = SimpleNamespace(pk=3, email="a@b.com", mobile="9876543210", agent_pincode="380001")
        sub = SimpleNamespace(pk=42, registration_amount=5899, selected_plan="Professional")
        _meta_capi_purchase(agent, sub, "renewal")
        event = post.call_args.kwargs["json"]["data"][0]
        self.assertEqual((event["event_name"], event["event_id"]), ("Purchase", "PAY_42"))
        self.assertEqual(
            event["custom_data"],
            {"value": 5899.0, "currency": "INR", "content_name": "Professional", "content_category": "renewal"},
        )

    def test_no_purchase_for_free_activation(self, post):
        agent = SimpleNamespace(pk=3, email="a@b.com", mobile="", agent_pincode="")
        _meta_capi_purchase(agent, SimpleNamespace(pk=1, registration_amount=0, selected_plan=""), "new")
        post.assert_not_called()

    def test_initiate_checkout_takes_logged_in_email(self, post):
        request = RequestFactory().post("/chooseplan/")
        request.user = SimpleNamespace(is_authenticated=True, email="agent@x.in")
        meta_capi.initiate_checkout(request, "order_ABC", 589900)
        event = post.call_args.kwargs["json"]["data"][0]
        self.assertEqual((event["event_name"], event["event_id"]), ("InitiateCheckout", "CHK_order_ABC"))
        self.assertEqual(event["custom_data"], {"value": 5899.0, "currency": "INR"})
        self.assertEqual(event["user_data"]["em"], [sha("agent@x.in")])

    def test_checkout_survives_a_tracking_bug(self, post):
        with patch.object(meta_capi, "user_data", side_effect=ValueError("bug")):
            meta_capi.initiate_checkout(RequestFactory().post("/"), "order_X", 100)
        post.assert_not_called()

    def test_ai_agent_order_purchase(self, post):
        from apps.agents.services.ai_agents import _meta_capi_purchase as ai_purchase

        agent = SimpleNamespace(pk=3, email="a@b.com", mobile="9876543210", agent_pincode="")
        ai_purchase(SimpleNamespace(pk=9, amount_paise=99900, artha_agent_id="sales", agent=agent))
        event = post.call_args.kwargs["json"]["data"][0]
        self.assertEqual((event["event_name"], event["event_id"]), ("Purchase", "AI_9"))
        self.assertEqual(event["custom_data"]["value"], 999.0)
        self.assertEqual(event["custom_data"]["content_category"], "ai_agent")

    def test_purchase_survives_a_tracking_bug(self, post):
        sub = SimpleNamespace(pk=1, registration_amount=100, selected_plan="x")
        _meta_capi_purchase(SimpleNamespace(), sub, "new")  # agent without fields: logged, skipped
        post.assert_not_called()
