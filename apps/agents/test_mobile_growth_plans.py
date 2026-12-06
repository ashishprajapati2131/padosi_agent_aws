"""Mobile API: Digital Growth Plans in the plans list and the upgrade handoff (FastAPI side)."""

import json
from datetime import datetime, timedelta
from decimal import Decimal

from django.test import SimpleTestCase


def _config(enabled=True, **plans):
    """growth_plans_config JSON; plans = {slug: {...overrides}}."""
    return json.dumps({"enabled": enabled, "plans": plans})


class MobileGrowthPlansTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from sqlalchemy import create_engine
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        import fastapi_app.models  # noqa: F401  (register every table)
        from fastapi_app.database import Base

        engine = create_engine(
            "sqlite:///:memory:",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        Base.metadata.create_all(bind=engine)
        cls.Session = sessionmaker(bind=engine)

    def setUp(self):
        from fastapi_app.models.agent_subscription import AgentSubscription
        from fastapi_app.models.plan_upgrade_handoff import PlanUpgradeHandoff
        from fastapi_app.models.site_setting import SiteSetting

        self.db = self.Session()
        for model in (SiteSetting, AgentSubscription, PlanUpgradeHandoff):
            self.db.query(model).delete()
        self.db.add(
            SiteSetting(
                key="pricing_config",
                group="pricing",
                value=json.dumps(
                    {
                        "starter": {"full_price": 1999},
                        "professional": {"full_price": 9999},
                    }
                ),
            )
        )
        self.db.commit()

    def tearDown(self):
        self.db.close()

    def _set_growth(self, raw):
        from fastapi_app.models.site_setting import SiteSetting

        self.db.add(SiteSetting(key="growth_plans_config", group="pricing", value=raw))
        self.db.commit()

    def _agent(self, plan_type="starter"):
        from fastapi_app.models.agent import Agent

        return Agent(
            id=1,
            fullname="A",
            email="a@example.com",
            mobile="9000000061",
            agent_pincode="380001",
            status="active",
            upgrade_discount_percent=0,
            plan_type=plan_type,
        )

    def _hold(self, slug, expires_at=None):
        from fastapi_app.models.agent_subscription import AgentSubscription

        self.db.add(
            AgentSubscription(
                agent_id=1,
                selected_plan="Growth Plan (Professional)",
                registration_amount=Decimal("59019"),
                payment_status="completed",
                status="active",
                growth_plan=slug,
                expires_at=expires_at or datetime.now() + timedelta(days=300),
            )
        )
        self.db.commit()

    def _list(self, plan_type="starter"):
        from fastapi_app.services.plan_service import PlanService

        return PlanService(self.db).get_plans_list(self._agent(plan_type))

    def _handoff(self, slug, plan_type="starter"):
        from fastapi_app.services.plan_upgrade_handoff import issue_plan_upgrade_handoff

        return issue_plan_upgrade_handoff(self.db, self._agent(plan_type), slug)

    def test_growth_off_leaves_the_classic_list_unchanged(self):
        self._set_growth(_config(enabled=False))
        resp = self._list()
        self.assertEqual([p.slug for p in resp.plans], ["starter", "professional"])
        self.assertFalse(resp.growth_plans_enabled)
        self.assertEqual(resp.growth_plans, [])
        self.assertIsNone(resp.current_growth_plan)

    def test_no_config_row_means_growth_off(self):
        resp = self._list()
        self.assertEqual((resp.growth_plans_enabled, resp.growth_plans), (False, []))

    def test_growth_on_lists_only_active_plans_with_website_prices(self):
        self._set_growth(
            _config(gp_legacy={"active": False}, gp_growth={"price": 50000})
        )
        resp = self._list()
        self.assertEqual([p.slug for p in resp.plans], ["starter", "professional"])
        self.assertTrue(resp.growth_plans_enabled)
        by_slug = {p.slug: p for p in resp.growth_plans}
        self.assertEqual(
            list(by_slug), ["gp_free", "gp_starter", "gp_professional", "gp_growth", "gp_limited"]
        )

        limited = by_slug["gp_limited"]
        self.assertEqual(
            (limited.base_price, limited.gst_amount, limited.final_price_inclusive_gst),
            (499999, 89999.82, 589999),
        )
        self.assertEqual(limited.formatted_price, "₹4,99,999")
        self.assertEqual(limited.formatted_final_price, "₹5,89,999")
        self.assertEqual(by_slug["gp_growth"].base_price, 50000)
        self.assertEqual(
            (by_slug["gp_free"].final_price_inclusive_gst, by_slug["gp_free"].formatted_price),
            (0, "Free"),
        )
        self.assertEqual(by_slug["gp_growth"].final_price_inclusive_gst, 59000)

        vaani = next(f for f in by_slug["gp_growth"].features if f.key == "vaani")
        self.assertEqual(
            (vaani.value, vaani.display_text, vaani.is_included, vaani.kind),
            (3000, "3,000 Minutes", True, "number"),
        )
        saarthi = next(f for f in by_slug["gp_starter"].features if f.key == "saarthi")
        self.assertFalse(saarthi.is_included)

    def test_app_shows_admin_wording_and_own_features(self):
        self._set_growth(
            json.dumps(
                {
                    "enabled": True,
                    "labels": {"vaani": {"label": "Vaani Calls"}},
                    "custom_features": [
                        {"key": "cf_cat001", "cat": "tools", "kind": "bool", "label": "Catalogue"}
                    ],
                    "plans": {"gp_growth": {"features": {"cf_cat001": True}}},
                }
            )
        )
        growth = next(p for p in self._list().growth_plans if p.slug == "gp_growth")
        by_key = {f.key: f for f in growth.features}
        self.assertEqual(by_key["vaani"].label, "Vaani Calls")
        self.assertEqual(
            (by_key["cf_cat001"].label, by_key["cf_cat001"].is_included, by_key["cf_cat001"].category),
            ("Catalogue", True, "tools"),
        )

    def test_current_growth_plan_is_the_paid_unexpired_one(self):
        from unittest.mock import patch

        self._set_growth(_config())
        self._hold("gp_starter", expires_at=datetime.now() - timedelta(days=1))
        with patch("fastapi_app.services.growth_plans.expiry_enforced", return_value=True):
            self.assertIsNone(self._list().current_growth_plan)
        # Expiry switch off (the default): an expired plan still counts, like classic plans.
        with patch("fastapi_app.services.growth_plans.expiry_enforced", return_value=False):
            self.assertEqual(self._list().current_growth_plan, "gp_starter")
        self._hold("gp_growth")
        with patch("fastapi_app.services.growth_plans.expiry_enforced", return_value=True):
            self.assertEqual(self._list().current_growth_plan, "gp_growth")

    def test_upgrade_targets_skip_cheaper_and_lower_tier_plans(self):
        from fastapi_app.services.plan_upgrade_handoff import growth_upgrade_targets

        self._set_growth(_config())
        self.assertEqual(
            growth_upgrade_targets(self.db, self._agent("free_trial")),
            ["gp_starter", "gp_professional", "gp_growth", "gp_legacy", "gp_limited"],
        )
        self.assertEqual(
            growth_upgrade_targets(self.db, self._agent("professional")),
            ["gp_professional", "gp_growth", "gp_legacy", "gp_limited"],
        )
        self._hold("gp_growth")
        self.assertEqual(
            growth_upgrade_targets(self.db, self._agent("professional")),
            ["gp_legacy", "gp_limited"],
        )

    def test_upgrade_targets_empty_when_growth_off(self):
        from fastapi_app.services.plan_upgrade_handoff import growth_upgrade_targets

        self._set_growth(_config(enabled=False))
        self.assertEqual(growth_upgrade_targets(self.db, self._agent()), [])

    def test_handoff_accepts_a_live_growth_plan(self):
        from fastapi_app.models.plan_upgrade_handoff import PlanUpgradeHandoff

        self._set_growth(_config())
        body = self._handoff("gp_growth")
        self.assertEqual(body["plan_slug"], "gp_growth")
        self.assertIn("/agent/app-upgrade/?token=", body["url"])
        self.assertEqual(self.db.query(PlanUpgradeHandoff).one().plan_slug, "gp_growth")

    def test_handoff_rejects_a_switched_off_growth_plan(self):
        from fastapi import HTTPException

        self._set_growth(_config(gp_growth={"active": False}))
        with self.assertRaises(HTTPException) as ctx:
            self._handoff("gp_growth")
        self.assertEqual(ctx.exception.status_code, 409)

    def test_handoff_rejects_growth_plans_while_master_switch_is_off(self):
        from fastapi import HTTPException

        self._set_growth(_config(enabled=False))
        with self.assertRaises(HTTPException) as ctx:
            self._handoff("gp_starter")
        self.assertEqual(ctx.exception.status_code, 409)

    def test_classic_handoff_is_unchanged(self):
        from fastapi import HTTPException

        self._set_growth(_config())
        self.assertEqual(self._handoff("professional")["plan_slug"], "professional")
        with self.assertRaises(HTTPException) as ctx:
            self._handoff("exclusive")
        self.assertEqual(ctx.exception.status_code, 400)

    def _overview(self, plan_type="starter"):
        from fastapi_app.services.plan_upgrade_handoff import upgrade_overview

        return upgrade_overview(self.db, self._agent(plan_type))

    def test_can_upgrade_counts_growth_plans(self):
        self._set_growth(_config())
        o = self._overview("professional")  # classic professional: no classic step up left
        self.assertTrue(o["can_upgrade"])
        self.assertEqual(o["suggested_plan_slug"], "gp_professional")
        self.assertNotIn("gp_starter", o["allowed_growth_slugs"])

    def test_growth_holder_gets_no_classic_upgrade(self):
        from fastapi import HTTPException

        self._set_growth(_config())
        self._hold("gp_starter")
        o = self._overview("starter")
        self.assertEqual(o["allowed_plan_slugs"], [])
        self.assertEqual(o["suggested_plan_slug"], "gp_professional")
        with self.assertRaises(HTTPException) as ctx:
            self._handoff("professional")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(self._handoff(None)["plan_slug"], "gp_professional")

    def test_top_plan_holder_cannot_upgrade(self):
        self._set_growth(_config())
        self._hold("gp_limited")
        o = self._overview("professional")
        self.assertFalse(o["can_upgrade"])
        self.assertEqual((o["allowed_plan_slugs"], o["allowed_growth_slugs"]), ([], []))

    def test_growth_off_keeps_classic_status(self):
        self._set_growth(_config(enabled=False))
        o = self._overview("starter")
        self.assertEqual(o["suggested_plan_slug"], "professional")
        self.assertTrue(o["can_upgrade"])


class SubscriptionQueriesBeforeMigrationTests(SimpleTestCase):
    """The API must keep working if it starts before migration agents/0046 adds growth_plan."""

    def test_old_table_without_growth_plan_column(self):
        from sqlalchemy import create_engine, text
        from sqlalchemy.orm import sessionmaker
        from sqlalchemy.pool import StaticPool

        from fastapi_app.models.agent_subscription import AgentSubscription
        from fastapi_app.services import growth_plans

        engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False},
                               poolclass=StaticPool)
        with engine.begin() as conn:
            conn.execute(text(
                "CREATE TABLE agent_subscriptions (id INTEGER PRIMARY KEY, agent_id INTEGER NOT NULL, "
                "selected_plan VARCHAR(191) NOT NULL, promo_code VARCHAR(191), registration_amount NUMERIC(10,2) NOT NULL, "
                "razorpay_order_id VARCHAR(191), razorpay_payment_id VARCHAR(191), razorpay_signature VARCHAR(191), "
                "payment_status VARCHAR(50), status VARCHAR(50), starts_at DATETIME, expires_at DATETIME, "
                "created_at DATETIME, updated_at DATETIME)"))
            conn.execute(text(
                "INSERT INTO agent_subscriptions (agent_id, selected_plan, registration_amount, payment_status, status) "
                "VALUES (1, 'Starter''s Plan', 2359, 'completed', 'active')"))
        db = sessionmaker(bind=engine)()
        self.assertEqual(db.query(AgentSubscription).one().selected_plan, "Starter's Plan")

        class _A:
            id = 1
            plan_type = "starter"

        from fastapi_app.services.plan_upgrade_handoff import upgrade_overview

        with self.assertRaises(Exception):
            growth_plans.current_growth_slug(db, _A())
        db.rollback()
        self.assertEqual(upgrade_overview(db, _A())["allowed_growth_slugs"], [])
        db.close()
