"""Mission MDRT 2027 page: tracking, WhatsApp link, admin pages.
Run: python manage.py test apps.wa_agent_bot.test_mdrt2027
"""

import json
from unittest.mock import patch

from django.core.cache import cache
from django.test import Client, RequestFactory, TestCase

from apps.wa_agent_bot.models import MdrtEvent, MdrtJourney, WaBotSession
from apps.wa_agent_bot.services import mdrt2027

TOKEN = "abcdefghij0123456789xyz"


class MdrtPageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.c = Client(enforce_csrf_checks=False)
        self.url = "/LIC/MissionMDRT2027/track/"

    def track(self, step, action="view", data=None, token=TOKEN, **extra):
        return self.c.post(
            self.url,
            json.dumps(
                {
                    "t": token,
                    "step": step,
                    "action": action,
                    "data": data or {},
                    **extra,
                }
            ),
            content_type="application/json",
        )

    def test_page_renders_any_case(self):
        for path in ("/LIC/MissionMDRT2027", "/lic/missionmdrt2027/", "/LIC/MissionMDRT2027/"):
            r = self.c.get(path, follow=True)
            self.assertEqual(r.status_code, 200, path)
            self.assertContains(r, "Mission MDRT 2027")

    def test_page_off_returns_404(self):
        mdrt2027.save_config(False, "", mdrt2027.DEFAULTS["plans"])
        self.assertEqual(self.c.get("/LIC/MissionMDRT2027").status_code, 404)

    def test_journey_records_every_step(self):
        self.track("landing")
        self.track("q1", "answer", {"current": "BM Club"})
        self.track("q2", "answer", {"current": "BM Club", "target": "MDRT"})
        self.track(
            "q3",
            "answer",
            {"current": "BM Club", "target": "MDRT", "avg": 30000, "customers": 174},
        )
        self.track(
            "plans",
            "pick",
            {"target": "MDRT", "plan": "legacy", "recommended": "legacy"},
        )
        self.track("q2", "view")  # going back never lowers furthest_step
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual(
            (j.current_club, j.target_club, j.avg_fyp, j.customers_needed),
            ("BM Club", "MDRT", 30000, 174),
        )
        self.assertEqual((j.chosen_plan, j.plan_price), ("legacy", 99999))
        self.assertEqual((j.furthest_step, j.last_step), ("plans", "q2"))
        self.assertEqual(MdrtEvent.objects.filter(journey=j).count(), 6)
        # events keep only what changed
        self.assertEqual(
            MdrtEvent.objects.filter(journey=j, step="q2", action="answer").get().data,
            {"target_club": "MDRT"},
        )

    def test_unknown_values_ignored(self):
        self.track(
            "q1", "answer", {"current": "<script>", "plan": "free", "avg": "abc"}
        )
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual((j.current_club, j.chosen_plan, j.avg_fyp), ("", "", 0))

    def test_bad_token_rejected(self):
        self.assertEqual(self.track("landing", token="x").status_code, 400)
        self.assertFalse(MdrtJourney.objects.exists())

    def test_submit_validates_and_saves(self):
        r = self.track("done", "submit", {"name": "A", "mobile": "12345"})
        self.assertEqual(r.status_code, 400)
        self.assertEqual(set(r.json()["errors"]), {"name", "mobile", "email", "branch"})
        r = self.track(
            "done",
            "submit",
            {
                "name": "Ravi Shah",
                "mobile": "9825012345",
                "email": "ravi@example.com",
                "branch": "8xa",
                "plan": "growth",
            },
        )
        self.assertEqual(r.status_code, 200)
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual(
            (j.name, j.mobile, j.furthest_step, j.chosen_plan),
            ("Ravi Shah", "9825012345", "done", "growth"),
        )
        self.assertIsNotNone(j.submitted_at)
        self.assertNotIn("mobile", j.events.last().data)

    def test_whatsapp_link_is_signed_and_prefills(self):
        s = WaBotSession.objects.create(
            phone_number="919825099999",
            registration_data={"name": "Meena", "email": "m@x.in"},
        )
        text = mdrt2027.tag_link(
            "Go 👉 https://www.padosiagent.com/LIC/MissionMDRT2027", s
        )
        ref = text.split("?r=")[1]
        self.assertEqual(mdrt2027.session_id_from(ref), s.pk)
        self.assertIsNone(mdrt2027.session_id_from(ref + "x"))
        r = self.c.get("/LIC/MissionMDRT2027?r=" + ref)
        self.assertContains(r, "9825099999")
        self.assertContains(r, "Meena")
        self.track("landing", r=ref)
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual(
            (j.wa_session_id, j.source, j.mobile), (s.pk, "whatsapp", "9825099999")
        )

    def test_rate_limit(self):
        with patch("apps.wa_agent_bot.mdrt_views._rate_limited", return_value=True):
            self.assertEqual(self.track("landing").status_code, 429)


class MdrtAdminTests(TestCase):
    def setUp(self):
        self.rf = RequestFactory()
        j = MdrtJourney.objects.create(
            token=TOKEN, target_club="MDRT", chosen_plan="legacy", furthest_step="plans"
        )
        MdrtEvent.objects.create(
            journey=j, step="plans", action="pick", data={"chosen_plan": "legacy"}
        )
        self.j = j

    def req(self, path, method="get", data=None):
        from django.contrib.messages.storage.fallback import FallbackStorage

        r = getattr(self.rf, method)(path, data or {})
        r.session = {"admin_id": 1, "admin_role": "super"}
        r._messages = FallbackStorage(r)
        return r

    @patch(
        "apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1
    )
    def test_dashboard_detail_export_settings(self, _):
        from apps.admin_panel.views import mdrt2027_admin as v

        self.assertEqual(
            v.mdrt_dashboard(
                self.req("/admin/whatsapp/mdrt-2027/?step=plans")
            ).status_code,
            200,
        )
        self.assertEqual(v.mdrt_detail(self.req("/x/"), self.j.pk).status_code, 200)
        v.mdrt_detail(
            self.req("/x/", "post", {"status": "contacted", "admin_note": "called"}),
            self.j.pk,
        )
        self.j.refresh_from_db()
        self.assertEqual((self.j.status, self.j.admin_note), ("contacted", "called"))
        body = b"".join(v.mdrt_export(self.req("/x/")).streaming_content).decode(
            "utf-8"
        )
        self.assertIn("MDRT", body)
        v.mdrt_settings(
            self.req(
                "/x/",
                "post",
                {
                    "enabled": "on",
                    "legacy_name": "Legacy+",
                    "legacy_price": "88888",
                    "callback_number": "+91 98250 00000",
                },
            )
        )
        cfg = mdrt2027.get_config()
        self.assertEqual(mdrt2027.plan_by_key("legacy")["price"], 88888)
        self.assertEqual(cfg["callback_number"], "919825000000")
        self.assertEqual(
            cfg["plans"][0]["price"], 14999
        )  # untouched plan keeps its price

    def test_admin_pages_need_login(self):
        from apps.admin_panel.views import mdrt2027_admin as v

        r = self.rf.get("/admin/whatsapp/mdrt-2027/")
        r.session = {}
        self.assertEqual(v.mdrt_dashboard(r).status_code, 302)


class MdrtReportTests(TestCase):
    def setUp(self):
        cache.clear()
        self.c = Client()

    def submit(self):
        return self.c.post("/LIC/MissionMDRT2027/track/", json.dumps({
            "t": TOKEN, "step": "done", "action": "submit",
            "data": {"name": "Asha Rao", "mobile": "9825011111", "email": "asha@example.com", "branch": "8XA",
                     "current": "BM Club", "target": "MDRT", "avg": 30000}}), content_type="application/json")

    def test_branch_saved_and_report_pdf_only_after_submit(self):
        url = f"/LIC/MissionMDRT2027/report/?t={TOKEN}"
        self.assertEqual(self.c.get(url).status_code, 404)  # nothing submitted yet
        self.assertEqual(self.submit().status_code, 200)
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual(j.branch_code, "8XA")
        r = self.c.get(url)
        self.assertEqual((r.status_code, r["Content-Type"]), (200, "application/pdf"))
        self.assertTrue(r.content.startswith(b"%PDF"))
        self.assertTrue(j.events.filter(action="report_download").exists())
        self.assertEqual(self.c.get("/LIC/MissionMDRT2027/report/?t=" + "z" * 20).status_code, 404)

    def test_report_numbers(self):
        j = MdrtJourney(target_club="MDRT", avg_fyp=30000)
        ctx = mdrt2027.report_context(j)
        self.assertEqual((ctx["need"], ctx["per_month"], ctx["sprint"]), (174, 15, 87))
        self.assertEqual(ctx["months"][-1]["done"], 100)

    def test_page_shows_stall(self):
        mdrt2027.save_config(True, "", mdrt2027.DEFAULTS["plans"], "Stall 12, Hall B")
        self.assertContains(self.c.get("/LIC/MissionMDRT2027"), "Stall 12, Hall B")


class MdrtPartialDetailsTests(TestCase):
    def setUp(self):
        cache.clear()

    def field(self, name, value):
        return Client().post("/LIC/MissionMDRT2027/track/", json.dumps(
            {"t": TOKEN, "step": "details", "action": "field", "data": {"field": name, "value": value}}),
            content_type="application/json")

    def test_valid_fields_saved_before_submit_value_not_logged(self):
        self.field("mobile", "12345")  # invalid: ignored
        self.field("mobile", "9876543210")
        self.field("branch", "12b")
        self.field("name", "Neha")
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual((j.mobile, j.branch_code, j.name, j.submitted_at), ("9876543210", "12B", "Neha", None))
        self.assertEqual(j.events.last().data, {"field": "name"})
