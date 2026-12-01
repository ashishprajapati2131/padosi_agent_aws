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


class MdrtFullReportTests(TestCase):
    def setUp(self):
        from apps.agents.models import SubscriptionPlan

        SubscriptionPlan.objects.create(name="Starter", actual_price=4999, discounted_price=2999, sort_order=1)
        self.j = MdrtJourney.objects.create(token=TOKEN, name="Asha Rao", mobile="9825011111", email="asha@example.com",
                                            branch_code="88A", target_club="MDRT", current_club="ZM Club", avg_fyp=30000,
                                            submitted_at="2026-12-01 10:00:00", furthest_step="done", last_step="done")

    def admin(self, method, path, data=None, **kw):
        from django.contrib.messages.storage.fallback import FallbackStorage

        r = getattr(RequestFactory(), method)(path, data or {}, **kw)
        r.session = {"admin_id": 1, "admin_role": "super"}
        r._messages = FallbackStorage(r)
        return r

    def test_report_input_has_live_plans_links_and_one_sales_qr(self):
        from apps.admin_panel.models.qr_link import QrLink
        from apps.wa_agent_bot.services import mdrt2027_report as rep

        a = rep.report_input(self.j)
        b = rep.report_input(self.j)
        self.assertEqual(a["plans"][0]["name"], "Starter")
        self.assertEqual(a["plans"][0]["price"], 2999.0)
        self.assertIn("/agent-register-step1/", a["regUrl"])
        self.assertIn("/go/", a["salesQrUrl"])
        self.assertEqual(a["salesQrUrl"], b["salesQrUrl"])
        self.assertEqual(QrLink.objects.count(), 1)
        self.assertIn("Mission MDRT 2027 report", QrLink.objects.get().pre_text)

    def test_translate_keeps_tokens_and_caches(self):
        from apps.wa_agent_bot.services import mdrt2027_report as rep

        with patch.object(rep, "_ask_llm", return_value={"0": "નમસ્તે {0}", "1": "ખોટું"}) as ask:
            got = rep.translate("gu", ["Hello {0}", "Week {0} of {1}"])
            self.assertEqual(got, {"Hello {0}": "નમસ્તે {0}"})  # second lost its tokens: not saved
            rep.translate("gu", ["Hello {0}"])
            self.assertEqual(ask.call_count, 1)  # cached
        self.assertEqual(rep.fill("Hello {0}", "gu", "Asha"), "નમસ્તે Asha")

    @patch("apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1)
    def test_send_endpoint_stores_pdf_sends_and_records(self, _):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.admin_panel.views import mdrt2027_admin as v

        bad = SimpleUploadedFile("r.pdf", b"not a pdf", content_type="application/pdf")
        r = v.mdrt_report_send(self.admin("post", "/x/", {"pdf": bad, "lang": "gu", "whatsapp": "1"}), self.j.pk)
        self.assertEqual(r.status_code, 400)
        pdf = SimpleUploadedFile("r.pdf", b"%PDF-1.4 test", content_type="application/pdf")
        with patch("apps.wa_agent_bot.services.message_sender.send_document_message", return_value={"success": True}) as wa, \
                patch("apps.agents.services.brevo.email_service.send_generic", return_value=True) as em:
            r = v.mdrt_report_send(self.admin("post", "/x/", {"pdf": pdf, "lang": "en", "whatsapp": "1", "email": "1"}),
                                   self.j.pk)
        self.assertEqual(json.loads(r.content)["result"], {"whatsapp": "sent", "email": "sent"})
        self.assertEqual(wa.call_args[0][0], "919825011111")
        self.assertTrue(em.call_args.kwargs["attachment_path"].endswith(".pdf"))
        ev = self.j.events.get(action="report_sent")
        self.assertEqual((ev.data["lang"], ev.data["whatsapp"], ev.data["mail"]), ("en", "sent", "sent"))
        q = json.loads(v.mdrt_report_queue(self.admin("get", "/x/", {"unsent": "1"})).content)
        self.assertEqual(q["rows"], [])  # already sent

    @patch("apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1)
    def test_email_body_escapes_the_visitor_name(self, _):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.admin_panel.views import mdrt2027_admin as v

        MdrtJourney.objects.filter(pk=self.j.pk).update(name='<a href="https://evil.example">Claim bonus</a>')
        pdf = SimpleUploadedFile("r.pdf", b"%PDF-1.4 test", content_type="application/pdf")
        with patch("apps.agents.services.brevo.email_service.send_generic", return_value=True) as em:
            v.mdrt_report_send(self.admin("post", "/x/", {"pdf": pdf, "lang": "en", "email": "1"}), self.j.pk)
        body = em.call_args[0][3]
        self.assertNotIn('<a href="https://evil.example">', body)
        self.assertIn("&lt;a href=", body)

    def test_translations_live_in_their_own_table_not_site_settings(self):
        from apps.home.models.site_setting import SiteSetting
        from apps.wa_agent_bot.models import MdrtReportTranslation
        from apps.wa_agent_bot.services import mdrt2027_report as rep

        with patch.object(rep, "_ask_llm", return_value={"0": "નમસ્તે {0}"}):
            rep.translate("gu", ["Hello {0}"])
        self.assertEqual(MdrtReportTranslation.objects.get(lang="gu").data, {"Hello {0}": "નમસ્તે {0}"})
        self.assertFalse(SiteSetting.objects.filter(key="mdrt2027_report_i18n").exists())

    @patch("apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1)
    def test_bulk_queue_sends_once_per_number_and_skips_sprayed_numbers(self, _):
        from apps.admin_panel.views import mdrt2027_admin as v

        done = dict(target_club="MDRT", submitted_at="2026-12-01 11:00:00", furthest_step="done")
        MdrtJourney.objects.create(token="again-" + TOKEN, name="Asha again", mobile="9825011111", **done)
        for n in range(v.BULK_MAX_NUMBERS_PER_IP + 1):  # one IP typing in many strangers' numbers
            MdrtJourney.objects.create(token=f"spray{n}-{TOKEN}", mobile=f"98000000{n:02d}", ip="203.0.113.9", **done)
        wa = WaBotSession.objects.create(phone_number="919825099999")
        MdrtJourney.objects.create(token="wa-" + TOKEN, name="Meena", mobile="9825099999", ip="203.0.113.9",
                                   wa_session=wa, **done)

        q = json.loads(v.mdrt_report_queue(self.admin("get", "/x/")).content)

        self.assertEqual(sorted(r["mobile"] for r in q["rows"]), ["9825011111", "9825099999"])
        self.assertEqual(q["skipped"], v.BULK_MAX_NUMBERS_PER_IP + 1)
        self.assertEqual(next(r for r in q["rows"] if r["mobile"] == "9825011111")["name"], "Asha again")  # latest form
