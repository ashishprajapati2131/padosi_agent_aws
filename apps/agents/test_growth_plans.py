"""Digital Growth Plans: admin switch, plan/feature toggles, checkout and activation.

Uses the same mocked-gateway registration path as test_registration_e2e.
"""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.contrib.messages.storage.fallback import FallbackStorage
from django.contrib.sessions.middleware import SessionMiddleware
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone

from apps.agents.models import Agent, AgentSubscription
from apps.agents.services import growth_plans as gp
from apps.home.models import SiteSetting
from apps.home.models.pincode import Pincode

ORDER_ID = "order_GROWTHPLAN00001"
PAYMENT_ID = "pay_GROWTHPLAN00001"


def _turn_on(**plan_overrides):
    config = gp.default_config()
    config["enabled"] = True
    for slug, changes in plan_overrides.items():
        config["plans"][slug].update(changes)
    gp.save_config(config)
    return config


class GrowthConfigTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_defaults_match_the_plan_table(self):
        plans = {p["slug"]: p for p in gp.all_plans(gp.default_config())}
        self.assertEqual(
            [p["price"] for p in gp.all_plans(gp.default_config())],
            [0, 4999, 14999, 49999, 99999, 499999],
        )
        self.assertEqual(plans["gp_starter"]["features"]["personal_marketing"], "")
        self.assertEqual(
            plans["gp_professional"]["features"]["personal_marketing"], "A"
        )
        self.assertFalse(plans["gp_starter"]["features"]["ai_visibility"])
        self.assertTrue(plans["gp_professional"]["features"]["kriti"])
        self.assertEqual(plans["gp_growth"]["features"]["vaani"], 3000)
        self.assertEqual(plans["gp_legacy"]["features"]["arjun"], 50)
        self.assertEqual(plans["gp_limited"]["features"]["arjun"], 300)
        self.assertTrue(plans["gp_limited"]["features"]["secret_tools"])
        # Printed plan sheet: guaranteed profile visitors, MoneyBack badge on the top three
        self.assertEqual([p["features"]["profile_visitors"] for p in gp.all_plans(gp.default_config())],
                         [0, 0, 1000, 4500, 10000, 75000])
        self.assertEqual([p["money_back"] for p in gp.all_plans(gp.default_config())],
                         [False, False, False, True, True, True])
        # Free plan = the printed "Digital ID Only" column.
        free = plans["gp_free"]["features"]
        self.assertEqual(
            sorted(k for k, v in free.items() if v),
            ["business_planner", "business_tools", "digital_card", "website"],
        )
        self.assertFalse(plans["gp_legacy"]["features"]["secret_tools"])

    def test_order_labels_keep_the_base_tier_readable(self):
        from apps.agents.services.feature_unlock import plan_slug_from_name

        for plan in gp.PLANS:
            self.assertEqual(
                plan_slug_from_name(plan["order_label"]), plan["base"], plan["slug"]
            )
            self.assertEqual(
                gp.growth_slug_from_label(plan["order_label"]), plan["slug"]
            )
        self.assertEqual(gp.growth_slug_from_label("Professional's Plan"), "")

    def test_sanitize_drops_junk_and_clamps(self):
        config = gp.sanitize_config(
            {
                "enabled": "yes",
                "plans": {
                    "gp_growth": {
                        "price": "abc",
                        "features": {
                            "vaani": "-5",
                            "personal_marketing": "Z",
                            "kriti": "0",
                            "hack": 1,
                        },
                    },
                    "gp_legacy": {"price": 99999999},
                    "gp_evil": {"price": 1},
                },
            }
        )
        growth = config["plans"]["gp_growth"]
        self.assertTrue(config["enabled"])
        self.assertEqual(growth["price"], 49999)
        self.assertEqual(growth["features"]["vaani"], 0)
        self.assertEqual(growth["features"]["personal_marketing"], "")
        self.assertFalse(growth["features"]["kriti"])
        self.assertNotIn("hack", growth["features"])
        self.assertEqual(config["plans"]["gp_legacy"]["price"], 99999)
        self.assertNotIn("gp_evil", config["plans"])

    def test_admin_wording_and_own_features_are_kept_and_cleaned(self):
        config = gp.sanitize_config(
            {
                "labels": {
                    "website": {"label": " My Site ", "hint": ""},
                    "kriti": {"label": "  "},
                    "not_a_feature": {"label": "x"},
                },
                "custom_features": [
                    {"key": "cf_abc123", "cat": "tools", "kind": "number", "label": "Catalogue", "unit": "Items"},
                    {"key": "cf_abc123", "cat": "tools", "kind": "bool", "label": "Same key twice"},
                    {"key": "website", "cat": "tools", "kind": "bool", "label": "Takes a built-in key"},
                    {"key": "cf_bad999", "cat": "nowhere", "kind": "bool", "label": "Bad section"},
                    {"key": "cf_nolab1", "cat": "tools", "kind": "bool", "label": " "},
                ],
                "plans": {"gp_growth": {"features": {"cf_abc123": "25"}}},
            }
        )
        self.assertEqual(config["labels"], {"website": {"label": "My Site", "hint": ""}})
        self.assertEqual([c["key"] for c in config["custom_features"]], ["cf_abc123"])
        self.assertEqual(config["plans"]["gp_growth"]["features"]["cf_abc123"], 25)
        self.assertEqual(config["plans"]["gp_starter"]["features"]["cf_abc123"], 0)

        features = gp.feature_list(config)
        website = next(f for f in features if f["key"] == "website")
        self.assertEqual((website["label"], website["hint"]), ("My Site", ""))
        keys = [f["key"] for f in features]
        last_tool = [f["key"] for f in gp.FEATURES if f["cat"] == "tools"][-1]
        self.assertEqual(keys.index("cf_abc123"), keys.index(last_tool) + 1)

        plans = gp.all_plans(config)
        row = next(r for r in gp.comparison_rows(plans, config) if r["feature"]["key"] == "cf_abc123")
        self.assertEqual(row["cells"][3], {"on": True, "text": "25 Items"})  # gp_growth
        self.assertFalse(row["cells"][0]["on"])

    def test_live_plans_only_when_switched_on(self):
        self.assertEqual(gp.live_plans(), [])
        _turn_on(gp_legacy={"active": False})
        self.assertEqual(
            [p["slug"] for p in gp.live_plans()],
            ["gp_free", "gp_starter", "gp_professional", "gp_growth", "gp_limited"],
        )
        self.assertIsNone(gp.checkout_plan("gp_legacy"))
        self.assertEqual(gp.checkout_plan("gp_limited")["total"], 589999)

    def test_free_plan_has_no_price_and_is_only_for_signup(self):
        config = gp.sanitize_config(
            {"enabled": True, "plans": {"gp_free": {"price": 500, "money_back": True}}}
        )
        free = config["plans"]["gp_free"]
        self.assertEqual((free["price"], free["money_back"]), (0, False))
        gp.save_config(config)
        self.assertIsNone(gp.checkout_plan("gp_free"))  # upgrades, insurance, WhatsApp
        plan = gp.checkout_plan("gp_free", allow_free=True)
        self.assertEqual((plan["total"], plan["is_free"], plan["base"]), (0, True, "free_trial"))
        self.assertNotIn("gp_free", [p["slug"] for p in gp.live_plans(paid_only=True)])

    def test_inr_grouping(self):
        self.assertEqual(gp.inr(499999), "4,99,999")
        self.assertEqual(gp.inr(14999), "14,999")
        self.assertEqual(gp.inr(999), "999")


@override_settings(ALLOWED_HOSTS=["testserver", "localhost"])
class GrowthCheckoutTests(TestCase):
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
        SiteSetting.set_value(
            "pricing_config",
            {
                "starter": {"name": "Starter's Plan", "full_price": 1999},
                "professional": {"name": "Professional's Plan", "full_price": 4999},
            },
            "pricing",
        )
        SiteSetting.set_value(
            "trial_plan_config", {"price": 99, "duration_days": 30}, "pricing"
        )

    def _signup(self):
        r1 = self.client.post(
            "/agent-register-step1/",
            {
                "fullname": "Growth Agent",
                "email": "growth.agent@example.com",
                "mobile": "9876543211",
                "agent_pincode": "380001",
                "state": "Gujarat",
                "experience_range": "5",
                "segments[]": ["life"],
            },
        )
        self.assertTrue(r1.json()["success"], r1.content)
        self.client.post("/agent-register-step2/", {"bio": "Helping families."})

    def _order(self, plan_type, **extra):
        # Like the real helper: a ₹0 order opens no Razorpay order.
        with patch(
            "apps.agents.views.registration.create_checkout_order",
            side_effect=lambda amount, *a, **k: (ORDER_ID if amount else None, False),
        ) as create:
            r = self.client.post(
                "/agent-register/complete/",
                data={"plan_type": plan_type, **extra},
                content_type="application/json",
            )
        return r, create

    def test_page_shows_classic_plans_while_off(self):
        self._signup()
        page = self.client.get("/chooseplan/")
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, 'id="growthPlansView"')
        self.assertContains(page, '<div id="plansCardsView" class="plans-cards-view">')

    def test_page_shows_only_active_growth_plans_when_on(self):
        _turn_on(gp_growth={"active": False})
        self._signup()
        page = self.client.get("/chooseplan/")
        self.assertContains(page, 'id="growthPlansView"')
        self.assertContains(page, "selectPlanForPayment('gp_limited')")
        self.assertNotContains(page, "selectPlanForPayment('gp_growth')")
        self.assertContains(page, "₹4,99,999")
        self.assertContains(page, 'class="plans-cards-view" hidden')

    def test_all_plans_off_falls_back_to_classic(self):
        _turn_on(**{p["slug"]: {"active": False} for p in gp.PLANS})
        self._signup()
        page = self.client.get("/chooseplan/")
        self.assertNotContains(page, 'id="growthPlansView"')

    def test_switched_off_plan_cannot_be_bought(self):
        self._signup()
        r, create = self._order("gp_growth")
        self.assertEqual(r.status_code, 400)
        create.assert_not_called()
        self.assertFalse(AgentSubscription.objects.exists())

    def test_order_price_and_name_come_from_server_config(self):
        _turn_on()
        self._signup()
        r, create = self._order(
            "gp_growth", plan_name="Starter's Plan", displayed_total=1, total_amount=1
        )
        self.assertEqual(r.status_code, 200, r.content)
        amount_paise = create.call_args[0][0]
        self.assertEqual(amount_paise, 58999 * 100)  # 49,999 + 18% GST, rounded
        self.assertEqual(create.call_args.kwargs["notes"]["growth_plan"], "gp_growth")
        sub = AgentSubscription.objects.get(razorpay_order_id=ORDER_ID)
        self.assertEqual(sub.growth_plan, "gp_growth")
        self.assertEqual(sub.selected_plan, "Growth Plan (Professional)")
        self.assertEqual(sub.agent.plan_type, "professional")
        self.assertIsNone(sub.promo_code)

    def test_classic_order_has_no_growth_plan(self):
        _turn_on()  # classic checkout still works for any old open tab
        self._signup()
        r, _ = self._order("starter")
        self.assertEqual(r.status_code, 200, r.content)
        sub = AgentSubscription.objects.get(razorpay_order_id=ORDER_ID)
        self.assertIsNone(sub.growth_plan)
        self.assertEqual(sub.selected_plan, "Starter's Plan")

    @patch("apps.agents.views.registration.queue_invoice_and_welcome")
    def test_free_plan_signup_gets_profile_and_dashboard_but_no_listing(self, _queue):
        from apps.agents.services.account_auth import agent_can_access_dashboard
        from apps.home.services.agent_filters import listed_agents_queryset

        _turn_on()
        self._signup()
        r, create = self._order("gp_free", plan_name="Professional's Plan", displayed_total=1)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["success"], r.content)
        create.assert_called_once()
        self.assertEqual(create.call_args[0][0], 0)  # ₹0: no Razorpay order is opened
        sub = AgentSubscription.objects.get(growth_plan="gp_free")
        agent = Agent.objects.get(pk=sub.agent_id)
        self.assertEqual((sub.payment_status, sub.status), ("completed", "active"))
        self.assertEqual(sub.selected_plan, "Digital ID Only (Free)")
        self.assertIsNone(sub.expires_at)  # free forever
        self.assertEqual(agent.plan_type, "free_trial")
        self.assertIsNone(agent.trial_ends_at)
        self.assertEqual(agent.status, "pending_approval")
        self.assertTrue(agent_can_access_dashboard(agent))
        self.assertEqual(gp.agent_growth_plan(agent)["slug"], "gp_free")
        self.assertIn("show_profile_section", gp.unlocked_attrs(gp.agent_growth_plan(agent)))

        from apps.agents.test_registration_e2e import _no_favorites

        with _no_favorites():
            dash = self.client.get("/agent/dashboard/")  # logged in by the free checkout
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, "Digital ID Only")
        self.assertContains(dash, "Free forever")

        Agent.objects.filter(pk=agent.pk).update(status="active")  # even after approval
        self.assertFalse(listed_agents_queryset().filter(pk=agent.pk).exists())

        # A free agent can move up to any paid growth plan, never "down" to free again.
        self.assertTrue(gp.is_trial_or_unpaid(agent))
        options = [p["slug"] for p in gp.upgrade_options(agent, True)]
        self.assertEqual(options[0], "gp_starter")
        self.assertNotIn("gp_free", options)
        again, create = self._order("gp_free")  # signup session is closed after the free checkout
        self.assertFalse(again.json()["success"])
        create.assert_not_called()
        self.assertEqual(AgentSubscription.objects.filter(growth_plan="gp_free").count(), 1)

    def test_free_plan_switched_off_cannot_be_taken(self):
        _turn_on(gp_free={"active": False})
        self._signup()
        r, create = self._order("gp_free")
        self.assertEqual(r.status_code, 400)
        create.assert_not_called()

    def test_paid_trial_is_replaced_while_free_plan_is_on(self):
        _turn_on()
        self._signup()
        page = self.client.get("/chooseplan/")
        self.assertContains(page, "selectPlanForPayment('gp_free')")
        self.assertContains(page, "Start free")
        r, create = self._order("free_trial")
        self.assertEqual(r.status_code, 400)
        create.assert_not_called()

    def test_paid_trial_still_works_while_free_plan_is_off(self):
        _turn_on(gp_free={"active": False})
        self._signup()
        r, _ = self._order("free_trial")
        self.assertEqual(r.status_code, 200, r.content)

    @patch("apps.agents.views.registration.queue_invoice_and_welcome")
    def test_paid_growth_plan_activates_and_unlocks_features(self, _queue):
        _turn_on()
        self._signup()
        self._order("gp_starter")
        sub = AgentSubscription.objects.get(razorpay_order_id=ORDER_ID)
        client = MagicMock()
        client.utility.verify_payment_signature.return_value = True
        client.payment.fetch.return_value = {
            "status": "captured",
            "amount": int(sub.registration_amount * 100),
        }
        with patch(
            "apps.agents.views.registration.razorpay_client", return_value=client
        ):
            r = self.client.post(
                "/agent-register/verify-payment/",
                data={
                    "razorpay_order_id": ORDER_ID,
                    "razorpay_payment_id": PAYMENT_ID,
                    "razorpay_signature": "sig",
                },
                content_type="application/json",
            )
        self.assertTrue(r.json()["success"], r.json())
        sub.refresh_from_db()
        agent = Agent.objects.get(pk=sub.agent_id)
        self.assertEqual(sub.payment_status, "completed")
        self.assertEqual(agent.plan_type, "starter")
        self.assertEqual(gp.agent_growth_plan(agent)["slug"], "gp_starter")
        self.assertIn(
            "show_visibility_seo", gp.unlocked_attrs(gp.agent_growth_plan(agent))
        )
        _queue.assert_called_once()

        from apps.agents.test_registration_e2e import _no_favorites

        with _no_favorites():
            dash = self.client.get("/agent/dashboard/")
        self.assertContains(dash, "Your Digital Growth Plan")
        self.assertContains(dash, "Google 1st Page Rank")

        # Admin later stops selling the plan: the buyer keeps it until expiry.
        _turn_on(gp_starter={"active": False})
        self.assertEqual(gp.agent_growth_plan(agent)["slug"], "gp_starter")
        # A feature switched off in admin goes off for buyers right away.
        _turn_on(
            gp_starter={
                "features": {
                    **gp.default_config()["plans"]["gp_starter"]["features"],
                    "google_rank": False,
                }
            }
        )
        self.assertNotIn(
            "show_visibility_seo", gp.unlocked_attrs(gp.agent_growth_plan(agent))
        )

        sub.expires_at = timezone.now() - timedelta(days=1)
        sub.save(update_fields=["expires_at"])
        # Expiry switch off (default): kept, like classic plans. On: gone.
        self.assertEqual(gp.agent_growth_plan(agent)["slug"], "gp_starter")
        with patch("apps.agents.services.subscription_expiry.expiry_enforced", return_value=True):
            self.assertIsNone(gp.agent_growth_plan(agent))


class GrowthAdminTests(TestCase):
    def setUp(self):
        cache.clear()

    def _post(self, data):
        from apps.admin_panel.views.content import update_growth_plans

        request = RequestFactory().post("/admin/content/growth-plans/update/", data)
        SessionMiddleware(lambda r: None).process_request(request)
        request._messages = FallbackStorage(request)
        with patch(
            "apps.admin_panel.views.content._get_admin_from_session", return_value=3
        ):
            return update_growth_plans(request)

    def _form(self, **changes):
        data = {"enabled": "1"}
        for plan in gp.all_plans(gp.default_config()):
            data[f"{plan['slug']}__active"] = "1"
            data[f"{plan['slug']}__price"] = str(plan["price"])
            for key, value in plan["features"].items():
                if value not in (False, "", 0):
                    data[f"{plan['slug']}__f__{key}"] = (
                        "1" if value is True else str(value)
                    )
        data.update(changes)
        return {k: v for k, v in data.items() if v is not None}

    def test_price_change_is_kept_in_the_audit_log(self):
        with patch("apps.admin_panel.views.content.AdminActivityLog.log") as log:
            self._post(self._form(gp_starter__price="15999"))
        details = log.call_args.kwargs["details"]
        self.assertEqual(len(details["price_changes"]), 1)
        self.assertIn("15,999", details["price_changes"][0])

    def test_shared_upgrade_rule_matches_website_and_app(self):
        from plan_upgrade_handoff import growth_upgrade_allowed

        self.assertTrue(growth_upgrade_allowed(49999, "professional", 0, "starter"))
        self.assertFalse(growth_upgrade_allowed(14999, "starter", 0, "professional"))  # no step down
        self.assertFalse(growth_upgrade_allowed(14999, "starter", 49999, "professional"))  # holds pricier plan
        self.assertTrue(growth_upgrade_allowed(14999, "starter", 0, "professional", trial_or_unpaid=True))

    def test_save_toggles_plan_and_feature(self):
        response = self._post(
            self._form(
                **{
                    "gp_legacy__active": None,
                    "gp_growth__f__vaani": "4000",
                    "gp_growth__f__kriti": None,
                }
            )
        )
        self.assertEqual(response.status_code, 302)
        config = gp.get_config()
        self.assertTrue(config["enabled"])
        self.assertFalse(config["plans"]["gp_legacy"]["active"])
        self.assertEqual(config["plans"]["gp_growth"]["features"]["vaani"], 4000)
        self.assertFalse(config["plans"]["gp_growth"]["features"]["kriti"])
        self.assertTrue(config["plans"]["gp_limited"]["features"]["secret_tools"])

    def test_save_money_back_badge_and_terms(self):
        self._post(self._form(gp_growth__money_back="1", money_back_note="  Terms apply.  "))
        config = gp.get_config()
        self.assertTrue(config["plans"]["gp_growth"]["money_back"])
        self.assertFalse(config["plans"]["gp_limited"]["money_back"])  # unchecked box
        self.assertEqual(config["money_back_note"], "Terms apply.")

    def test_bad_price_is_rejected_without_saving(self):
        self._post(self._form(gp_growth__price="0"))
        self.assertFalse(gp.get_config()["enabled"])

    def test_admin_renames_adds_and_removes_features(self):
        response = self._post(
            self._form(
                text__website__label="My Own Website",
                text__website__hint="Self controlled",  # same as default: not stored
                new_label="WhatsApp Catalogue",
                new_cat="tools",
                new_kind="bool",
                add_feature="1",
            )
        )
        config = gp.get_config()
        self.assertEqual(config["labels"], {"website": {"label": "My Own Website"}})
        [custom] = config["custom_features"]
        key = custom["key"]
        self.assertEqual(
            (custom["label"], custom["cat"], custom["kind"]),
            ("WhatsApp Catalogue", "tools", "bool"),
        )
        self.assertTrue(response["Location"].endswith(f"#gpa-f-{key}"))
        self.assertFalse(any(p["features"][key] for p in config["plans"].values()))

        # Switch it on for one plan; a blanked name keeps the old one.
        self._post(self._form(**{f"gp_growth__f__{key}": "1", f"text__{key}__label": ""}))
        config = gp.get_config()
        self.assertTrue(config["plans"]["gp_growth"]["features"][key])
        self.assertEqual(config["custom_features"][0]["label"], "WhatsApp Catalogue")
        self.assertEqual(config["labels"], {"website": {"label": "My Own Website"}})
        growth = next(p for p in gp.all_plans(config) if p["slug"] == "gp_growth")
        labels = [item["feature"]["label"] for item in gp.plan_cards(growth, config)]
        self.assertIn("WhatsApp Catalogue", labels)
        self.assertIn("My Own Website", labels)

        # A blank built-in name goes back to the default.
        self._post(self._form(text__website__label="", delete_feature=key))
        config = gp.get_config()
        self.assertEqual(config["labels"], {})
        self.assertEqual(config["custom_features"], [])
        self.assertNotIn(key, config["plans"]["gp_growth"]["features"])

    def test_add_feature_without_a_name_saves_nothing(self):
        self._post(self._form(add_feature="1"))
        self.assertFalse(gp.get_config()["enabled"])

    def test_free_agents_show_in_approvals_only_under_the_free_filter(self):
        from apps.admin_panel.selectors.agents import fetch_queue_rows
        from apps.admin_panel.views.agents import _build_queue_query

        free = Agent.objects.create(fullname="Free Agent", email="free@example.com", mobile="9000000001", status="pending_approval", plan_type="free_trial")
        paid = Agent.objects.create(fullname="Paid Agent", email="paid@example.com", mobile="9000000002", status="pending_approval", plan_type="starter")
        AgentSubscription.objects.create(agent=free, selected_plan="Digital ID Only (Free)", growth_plan="gp_free", registration_amount=0, payment_status="completed", status="active")
        AgentSubscription.objects.create(agent=paid, selected_plan="Starter Growth Plan", growth_plan="gp_starter", registration_amount=5899, payment_status="completed", status="active", razorpay_order_id="order_X1", razorpay_payment_id="pay_X1")

        def ids(plan_filter):
            query, params = _build_queue_query("pending_approval", "", plan_filter, "", "All Events", "newest")
            return {row["id"] for row in fetch_queue_rows(query, params)}

        self.assertEqual(ids("All Plans"), {paid.pk})
        self.assertEqual(ids("Free"), {free.pk})

    def test_master_switch_off(self):
        self._post(self._form(enabled=None))
        self.assertEqual(gp.live_plans(), [])


@override_settings(ALLOWED_HOSTS=["testserver", "localhost"])
class GrowthUpgradeRenewalTests(TestCase):
    """Dashboard upgrade, renewal and activation with growth plans."""

    def setUp(self):
        import json as _json

        from django.contrib.auth.models import User

        self.json = _json
        cache.clear()
        SiteSetting.set_value("pricing_config", {
            "starter": {"name": "Starter's Plan", "full_price": 1999},
            "professional": {"name": "Professional's Plan", "full_price": 9999},
        }, "pricing")
        _turn_on()
        self.user = User.objects.create_user("gpu", "gpu@example.com", "x")
        self.agent = Agent.objects.create(user=self.user, fullname="Gpu", email="gpu@example.com",
                                          mobile="9000000777", status="active", plan_type="professional")
        self.client.force_login(self.user)

    def _hold(self, slug, days=100):
        plan = gp.PLAN_BY_SLUG[slug]
        return AgentSubscription.objects.create(
            agent=self.agent, selected_plan=plan["order_label"], growth_plan=slug,
            registration_amount="1.00", payment_status="completed", status="active",
            starts_at=timezone.now(), expires_at=timezone.now() + timedelta(days=days),
            razorpay_order_id=f"order_HOLD{slug}", razorpay_payment_id=f"pay_HOLD{slug}",
        )

    def _upgrade(self, plan):
        with patch("apps.agents.services.razorpay_checkout.create_checkout_order",
                   return_value=("order_GPUPGRADE0001", False)) as create:
            resp = self.client.post("/agent/upgrade-plan/", data=self.json.dumps({"plan_type": plan}),
                                    content_type="application/json")
        return resp, (create.call_args.args[0] if create.called else None)

    def test_growth_holder_upgrades_to_pricier_growth_plan(self):
        self._hold("gp_professional")
        resp, amount = self._upgrade("gp_growth")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(amount, 58999 * 100)
        sub = AgentSubscription.objects.get(razorpay_order_id="order_GPUPGRADE0001")
        self.assertEqual(sub.growth_plan, "gp_growth")
        self.assertEqual(sub.selected_plan, "Growth Plan (Professional)")

    def test_growth_holder_cannot_step_down_or_buy_classic(self):
        self._hold("gp_growth")
        for plan in ("gp_professional", "gp_growth", "professional"):
            resp, amount = self._upgrade(plan)
            self.assertEqual(resp.status_code, 400, plan)
            self.assertIsNone(amount, plan)

    def test_classic_professional_cannot_take_growth_starter(self):
        AgentSubscription.objects.create(
            agent=self.agent, selected_plan="Professional's Plan", registration_amount="11799.00",
            payment_status="completed", status="active",
            razorpay_order_id="order_CLASSICPRO01", razorpay_payment_id="pay_CLASSICPRO01")
        resp, _ = self._upgrade("gp_starter")
        self.assertEqual(resp.status_code, 400)
        resp, amount = self._upgrade("gp_professional")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertEqual(amount, 17699 * 100)

    def test_switched_off_growth_plan_cannot_be_upgraded_to(self):
        self._hold("gp_professional")
        _turn_on(gp_growth={"active": False})
        resp, amount = self._upgrade("gp_growth")
        self.assertEqual(resp.status_code, 400)
        self.assertIsNone(amount)

    def test_renewal_keeps_growth_plan_and_price_even_when_off_sale(self):
        from django.urls import reverse

        self._hold("gp_legacy")
        _turn_on(gp_legacy={"active": False})
        page = self.client.get(reverse("agents:agent_renew_plan"))
        self.assertContains(page, "Legacy Plan")
        self.client.post(reverse("agents:agent_renew_plan"))
        renewal = AgentSubscription.objects.get(agent=self.agent, selected_plan__endswith="(Renewal)")
        self.assertEqual(renewal.growth_plan, "gp_legacy")
        self.assertEqual(renewal.selected_plan, "Legacy Plan (Professional) (Renewal)")
        self.assertEqual(int(renewal.registration_amount), 117999)
        self.assertEqual(gp.growth_slug_from_label(renewal.selected_plan), "gp_legacy")

    def test_renewal_adds_a_year_and_a_step_up_keeps_the_days_left(self):
        from apps.agents.views.registration import _activate_paid_subscription

        held = self._hold("gp_growth", days=100)

        def pay(slug, order):
            plan = gp.PLAN_BY_SLUG[slug]
            sub = AgentSubscription.objects.create(
                agent=self.agent, selected_plan=plan["order_label"], growth_plan=slug,
                registration_amount="1.00", payment_status="pending", status="inactive",
                razorpay_order_id=order)
            with patch("apps.agents.views.registration._is_plan_upgrade_payment", return_value=True):
                sub, _ = _activate_paid_subscription(self.agent, sub, {"id": f"pay_{order}"}, queue_fulfilment=False)
            return sub

        renewed = pay("gp_growth", "order_RENEWSAME01")
        self.assertGreater(renewed.expires_at, held.expires_at + timedelta(days=364))
        moved = pay("gp_legacy", "order_MOVEUP00001")
        # 1 year for the new plan + every day still left on the old one (none lost).
        expected = renewed.expires_at + timedelta(days=365)
        self.assertLess(abs((moved.expires_at - expected).total_seconds()), 60)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.plan_type, "professional")
        self.assertEqual(gp.agent_growth_plan(self.agent)["slug"], "gp_legacy")

    def test_days_on_a_free_trial_are_not_carried_into_a_paid_plan(self):
        from apps.agents.views.registration import _activate_paid_subscription

        trial = self._hold("gp_growth", days=20)
        AgentSubscription.objects.filter(pk=trial.pk).update(registration_amount="0.00")
        sub = AgentSubscription.objects.create(
            agent=self.agent, selected_plan=gp.PLAN_BY_SLUG["gp_legacy"]["order_label"], growth_plan="gp_legacy",
            registration_amount="1.00", payment_status="pending", status="inactive",
            razorpay_order_id="order_FROMTRIAL01")
        with patch("apps.agents.views.registration._is_plan_upgrade_payment", return_value=True):
            sub, _ = _activate_paid_subscription(self.agent, sub, {"id": "pay_FROMTRIAL01"}, queue_fulfilment=False)
        self.assertLess(sub.expires_at, timezone.now() + timedelta(days=366))

    def test_dashboard_upgrade_slug_accepts_live_growth_plan(self):
        from apps.agents.services.plan_upgrade_handoff import dashboard_upgrade_slug

        self.assertEqual(dashboard_upgrade_slug(self.agent, "gp_growth"), "gp_growth")
        _turn_on(gp_growth={"active": False})
        self.assertEqual(dashboard_upgrade_slug(self.agent, "gp_growth"), "")

    def test_renewal_ignores_a_superseded_row_that_expires_later(self):
        """Classic row renewed early (expires 2028) then superseded by a growth plan (2027)."""
        from django.urls import reverse

        AgentSubscription.objects.create(
            agent=self.agent, selected_plan="Professional's Plan (Renewal)", registration_amount="11799.00",
            payment_status="completed", status="inactive",
            expires_at=timezone.now() + timedelta(days=700),
            razorpay_order_id="order_OLDCLASSIC01", razorpay_payment_id="pay_OLDCLASSIC01")
        self._hold("gp_growth", days=300)
        self.assertEqual(gp.renewal_growth_plan(self.agent)["slug"], "gp_growth")
        self.client.post(reverse("agents:agent_renew_plan"))
        renewal = AgentSubscription.objects.get(agent=self.agent, payment_status="pending")
        self.assertEqual(renewal.growth_plan, "gp_growth")
        self.assertEqual(int(renewal.registration_amount), 58999)

    def test_old_classic_row_named_like_a_plan_does_not_block_growth_checkout(self):
        """An old classic label must not count as already paid for a growth plan."""
        AgentSubscription.objects.create(
            agent=self.agent, selected_plan="Professional Plan", registration_amount="11799.00",
            payment_status="completed", status="active", expires_at=timezone.now() + timedelta(days=200),
            razorpay_order_id="order_LEGACYNAME01", razorpay_payment_id="pay_LEGACYNAME01")
        self.agent.plan_type = "starter"
        self.agent.save(update_fields=["plan_type"])
        resp, amount = self._upgrade("gp_professional")
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertNotIn("already_completed", resp.json())
        self.assertEqual(amount, 17699 * 100)
        self.assertEqual(gp.growth_slug_from_label("Professional Plan"), "")
