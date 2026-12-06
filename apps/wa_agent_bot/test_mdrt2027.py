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
        for path in (
            "/LIC/MissionMDRT2027",
            "/lic/missionmdrt2027/",
            "/LIC/MissionMDRT2027/",
        ):
            r = self.c.get(path, follow=True)
            self.assertEqual(r.status_code, 200, path)
            self.assertContains(r, "Mission MDRT 2027")

    def test_page_off_returns_404(self):
        mdrt2027.save_config(False, "")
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
        self.track("report", "view", {"target": "MDRT"})
        self.track("q2", "view")  # going back never lowers furthest_step
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual(
            (j.current_club, j.target_club, j.avg_fyp, j.customers_needed),
            ("BM Club", "MDRT", 30000, 174),
        )
        self.assertEqual((j.furthest_step, j.last_step), ("report", "q2"))
        self.assertEqual(MdrtEvent.objects.filter(journey=j).count(), 6)
        # events keep only what changed
        self.assertEqual(
            MdrtEvent.objects.filter(journey=j, step="q2", action="answer").get().data,
            {"target_club": "MDRT"},
        )

    def test_unknown_values_ignored(self):
        self.track(
            "q1", "answer", {"current": "<script>", "avg": "abc"}
        )
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual((j.current_club, j.avg_fyp), ("", 0))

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
            },
        )
        self.assertEqual(r.status_code, 200)
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual(
            (j.name, j.mobile, j.branch_code, j.furthest_step),
            ("Ravi Shah", "9825012345", "8XA", "done"),
        )
        self.assertIsNotNone(j.submitted_at)
        # contact details stay on the journey row, out of the event log
        self.assertFalse({"name", "mobile", "email", "branch"} & set(j.events.last().data))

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
        # an old row: "plans" was a step (after "report") before the plan picker was removed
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
        self.assertNotIn("Recommended plan", body)
        v.mdrt_settings(
            self.req(
                "/x/",
                "post",
                {
                    "enabled": "on",
                    "stall": "Stall 12",
                    "callback_number": "+91 98250 00000",
                    "sales_number": "+91 70000 00001",
                },
            )
        )
        cfg = mdrt2027.get_config()
        self.assertEqual(
            (cfg["callback_number"], cfg["stall"], cfg["sales_number"]), ("919825000000", "Stall 12", "917000000001")
        )
        self.assertNotIn("plans", cfg)

    @patch(
        "apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1
    )
    def test_dashboard_counts_journeys_not_events(self, _):
        from apps.admin_panel.views import mdrt2027_admin as v

        done = MdrtJourney.objects.create(
            token="d" + TOKEN, furthest_step="done", submitted_at="2026-12-01 10:00:00", source="whatsapp"
        )
        for action in ("whatsapp_received", "whatsapp_received", "report_sent", "view"):
            MdrtEvent.objects.create(journey=done, step="done", action=action)
        with patch.object(v, "render", return_value=None) as render:
            v.mdrt_dashboard(self.req("/x/"))
        ctx = render.call_args[0][2]
        self.assertEqual(
            (ctx["total"], ctx["submitted"], ctx["whatsapp"], ctx["wa_received"]), (2, 1, 1, 1)
        )
        funnel = {f["key"]: f["n"] for f in ctx["funnel"]}
        self.assertEqual((funnel["landing"], funnel["report"], funnel["details"], funnel["done"]), (2, 2, 1, 1))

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
        return self.c.post(
            "/LIC/MissionMDRT2027/track/",
            json.dumps(
                {
                    "t": TOKEN,
                    "step": "done",
                    "action": "submit",
                    "data": {
                        "name": "Asha Rao",
                        "mobile": "9825011111",
                        "email": "asha@example.com",
                        "branch": "8XA",
                        "current": "BM Club",
                        "target": "MDRT",
                        "avg": 30000,
                    },
                }
            ),
            content_type="application/json",
        )

    @patch("apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1)
    def test_one_pager_is_admin_only_pdf_and_public_download_is_gone(self, _):
        from apps.admin_panel.views import mdrt2027_admin as v

        self.assertEqual(self.submit().status_code, 200)
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual(j.branch_code, "8XA")
        self.assertEqual(self.c.get(f"/LIC/MissionMDRT2027/report/?t={TOKEN}").status_code, 404)  # no public PDF
        req = RequestFactory().get("/x/")
        req.session = {"admin_id": 1}
        r = v.mdrt_one_pager(req, j.pk)
        self.assertEqual(r["Content-Type"], "application/pdf")
        self.assertTrue(r.content.startswith(b"%PDF"))
        self.assertTrue(j.events.filter(action="one_pager_opened").exists())

    def test_report_numbers_follow_the_season_split(self):
        j = MdrtJourney(target_club="MDRT", avg_fyp=30000, missing=["Regular Training"])
        ctx = mdrt2027.report_context(j)
        self.assertEqual(ctx["need"], 174)
        self.assertEqual(ctx["months"][-1]["done"], 100)
        self.assertEqual(ctx["peak_month"], max(m["customers"] for m in ctx["months"]))  # March is the top peak
        self.assertEqual([m["peak"] for m in ctx["months"]].count(True), 5)  # Jan–Mar and Nov–Dec
        self.assertEqual(ctx["missing"], ["Regular Training"])

    @patch("apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1)
    def test_one_pager_needs_answers_and_survives_pdf_errors(self, _):
        from apps.admin_panel.views import mdrt2027_admin as v

        j = MdrtJourney.objects.create(token=TOKEN, name="Asha")
        req = RequestFactory().get("/x/")
        req.session = {"admin_id": 1}
        self.assertEqual(v.mdrt_one_pager(req, j.pk).status_code, 404)
        j.target_club, j.avg_fyp = "MDRT", 30000
        j.save()
        with patch("apps.wa_agent_bot.services.mdrt2027_report.one_pager_pdf", side_effect=ValueError("x")):
            self.assertEqual(v.mdrt_one_pager(req, j.pk).status_code, 500)


class MdrtPartialDetailsTests(TestCase):
    def setUp(self):
        cache.clear()

    def field(self, name, value):
        return Client().post(
            "/LIC/MissionMDRT2027/track/",
            json.dumps(
                {
                    "t": TOKEN,
                    "step": "details",
                    "action": "field",
                    "data": {"field": name, "value": value},
                }
            ),
            content_type="application/json",
        )

    def test_valid_fields_saved_before_submit_value_not_logged(self):
        self.field("mobile", "12345")  # invalid: ignored
        self.field("mobile", "9876543210")
        self.field("branch", "12b")
        self.field("name", "Neha")
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual(
            (j.mobile, j.branch_code, j.name, j.submitted_at),
            ("9876543210", "12B", "Neha", None),
        )
        self.assertEqual(j.events.last().data, {"field": "name"})


class MdrtFullReportTests(TestCase):
    def setUp(self):
        self.j = MdrtJourney.objects.create(
            token=TOKEN,
            name="Asha Rao",
            mobile="9825011111",
            email="asha@example.com",
            branch_code="88A",
            target_club="MDRT",
            current_club="ZM Club",
            avg_fyp=30000,
            submitted_at="2026-12-01 10:00:00",
            furthest_step="done",
            last_step="done",
        )

    def admin(self, method, path, data=None, **kw):
        from django.contrib.messages.storage.fallback import FallbackStorage

        r = getattr(RequestFactory(), method)(path, data or {}, **kw)
        r.session = {"admin_id": 1, "admin_role": "super"}
        r._messages = FallbackStorage(r)
        return r

    def test_report_input_has_growth_plans_links_and_the_sales_whatsapp(self):
        from apps.agents.services import growth_plans
        from apps.wa_agent_bot.services import mdrt2027_report as rep

        mdrt2027.save_config(True, "", "Stall 12, Hall B")
        a = rep.report_input(self.j)
        b = rep.report_input(self.j)
        # the same paid Digital Growth Plans as /chooseplan/ (the free plan is a website signup)
        gp = [p for p in growth_plans.all_plans() if p["active"] and not p["is_free"]]
        self.assertEqual([(p["name"], p["price"]) for p in a["plans"]], [(p["name"], float(p["price"])) for p in gp])
        self.assertEqual(list(a["plans"][0]["features"]), [c[1] for c in growth_plans.CATEGORIES])
        self.assertEqual((a["plans"][0]["name"], a["plans"][0]["features"]["Social Media"]), ("Starter", False))
        self.assertTrue(a["plans"][1]["features"]["Social Media"])
        self.assertEqual((a["stall"], a["cur"]), ("Stall 12, Hall B", "ZM Club"))
        self.assertTrue(a["regUrl"].endswith("/agent-registration/"))
        # straight into the sales inbox, no redirect through our own site
        self.assertTrue(a["salesQrUrl"].startswith("https://wa.me/919898555437?text="))
        self.assertIn("Mission+MDRT+2027+report", a["salesQrUrl"])
        self.assertEqual(a["salesQrUrl"], b["salesQrUrl"])
        # the admin can change the number in MDRT settings
        mdrt2027.save_config(True, "", "", "917000000001")
        self.assertTrue(rep.report_input(self.j)["salesQrUrl"].startswith("https://wa.me/917000000001?text="))

    def test_translate_keeps_tokens_and_caches(self):
        from apps.wa_agent_bot.services import mdrt2027_report as rep

        with patch.object(
            rep, "_ask_llm", return_value={"0": "નમસ્તે {0}", "1": "ખોટું"}
        ) as ask:
            got = rep.translate("gu", ["Hello {0}", "Week {0} of {1}"])
            self.assertEqual(
                got, {"Hello {0}": "નમસ્તે {0}"}
            )  # second lost its tokens: not saved
            rep.translate("gu", ["Hello {0}"])
            self.assertEqual(ask.call_count, 1)  # cached
        self.assertEqual(rep.fill("Hello {0}", "gu", "Asha"), "નમસ્તે Asha")

    @patch(
        "apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1
    )
    def test_send_endpoint_stores_pdf_sends_and_records(self, _):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.admin_panel.views import mdrt2027_admin as v

        bad = SimpleUploadedFile("r.pdf", b"not a pdf", content_type="application/pdf")
        r = v.mdrt_report_send(
            self.admin("post", "/x/", {"pdf": bad, "lang": "gu", "whatsapp": "1"}),
            self.j.pk,
        )
        self.assertEqual(r.status_code, 400)
        pdf = SimpleUploadedFile(
            "r.pdf", b"%PDF-1.4 test", content_type="application/pdf"
        )
        with (
            patch(
                "apps.wa_agent_bot.services.message_sender.send_document_message",
                return_value={"success": True},
            ) as wa,
            patch(
                "apps.agents.services.brevo.email_service.send_generic",
                return_value=True,
            ) as em,
        ):
            r = v.mdrt_report_send(
                self.admin(
                    "post",
                    "/x/",
                    {"pdf": pdf, "lang": "en", "whatsapp": "1", "email": "1"},
                ),
                self.j.pk,
            )
        self.assertEqual(
            json.loads(r.content)["result"], {"whatsapp": "sent", "email": "sent"}
        )
        self.assertEqual(wa.call_args[0][0], "919825011111")
        self.assertTrue(em.call_args.kwargs["attachment_path"].endswith(".pdf"))
        ev = self.j.events.get(action="report_sent")
        self.assertEqual(
            (ev.data["lang"], ev.data["whatsapp"], ev.data["mail"]),
            ("en", "sent", "sent"),
        )
        q = json.loads(
            v.mdrt_report_queue(self.admin("get", "/x/", {"unsent": "1"})).content
        )
        self.assertEqual(q["rows"], [])  # already sent

    @patch(
        "apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1
    )
    def test_email_body_escapes_the_visitor_name(self, _):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.admin_panel.views import mdrt2027_admin as v

        MdrtJourney.objects.filter(pk=self.j.pk).update(
            name='<a href="https://evil.example">Claim bonus</a>'
        )
        pdf = SimpleUploadedFile(
            "r.pdf", b"%PDF-1.4 test", content_type="application/pdf"
        )
        with patch(
            "apps.agents.services.brevo.email_service.send_generic", return_value=True
        ) as em:
            v.mdrt_report_send(
                self.admin("post", "/x/", {"pdf": pdf, "lang": "en", "email": "1"}),
                self.j.pk,
            )
        body = em.call_args[0][3]
        self.assertNotIn('<a href="https://evil.example">', body)
        self.assertIn("&lt;a href=", body)

    def test_translations_live_in_their_own_table_not_site_settings(self):
        from apps.home.models.site_setting import SiteSetting
        from apps.wa_agent_bot.models import MdrtReportTranslation
        from apps.wa_agent_bot.services import mdrt2027_report as rep

        with patch.object(rep, "_ask_llm", return_value={"0": "નમસ્તે {0}"}):
            rep.translate("gu", ["Hello {0}"])
        self.assertEqual(
            MdrtReportTranslation.objects.get(lang="gu").data, {"Hello {0}": "નમસ્તે {0}"}
        )
        self.assertFalse(
            SiteSetting.objects.filter(key="mdrt2027_report_i18n").exists()
        )

    @patch(
        "apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1
    )
    def test_bulk_queue_sends_once_per_number_and_skips_sprayed_numbers(self, _):
        from apps.admin_panel.views import mdrt2027_admin as v

        done = dict(
            target_club="MDRT", submitted_at="2026-12-01 11:00:00", furthest_step="done"
        )
        MdrtJourney.objects.create(
            token="again-" + TOKEN, name="Asha again", mobile="9825011111", **done
        )
        for n in range(
            v.BULK_MAX_NUMBERS_PER_IP + 1
        ):  # one IP typing in many strangers' numbers
            MdrtJourney.objects.create(
                token=f"spray{n}-{TOKEN}",
                mobile=f"98000000{n:02d}",
                ip="203.0.113.9",
                **done,
            )
        wa = WaBotSession.objects.create(phone_number="919825099999")
        MdrtJourney.objects.create(
            token="wa-" + TOKEN,
            name="Meena",
            mobile="9825099999",
            ip="203.0.113.9",
            wa_session=wa,
            **done,
        )

        q = json.loads(v.mdrt_report_queue(self.admin("get", "/x/")).content)

        self.assertEqual(
            sorted(r["mobile"] for r in q["rows"]), ["9825011111", "9825099999"]
        )
        self.assertEqual(q["skipped"], v.BULK_MAX_NUMBERS_PER_IP + 1)
        self.assertEqual(
            next(r for r in q["rows"] if r["mobile"] == "9825011111")["name"],
            "Asha again",
        )  # latest form


class MdrtReviewFixTests(TestCase):
    """Report send outcome, event cap, lost updates, public write limits, retention, signed link."""

    def setUp(self):
        cache.clear()
        self.j = MdrtJourney.objects.create(
            token=TOKEN,
            name="Asha Rao",
            mobile="9825011111",
            email="asha@example.com",
            target_club="MDRT",
            avg_fyp=30000,
            submitted_at="2026-12-01 10:00:00",
            furthest_step="done",
            last_step="done",
        )

    def admin(self, method, path, data=None, **kw):
        r = getattr(RequestFactory(), method)(path, data or {}, **kw)
        r.session = {"admin_id": 1, "admin_role": "super"}
        return r

    def track(self, token, step="landing", action="view", data=None):
        return Client().post(
            "/LIC/MissionMDRT2027/track/",
            json.dumps(
                {"t": token, "step": step, "action": action, "data": data or {}}
            ),
            content_type="application/json",
        )

    @patch(
        "apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1
    )
    def test_failed_send_is_not_marked_sent_and_stays_in_unsent_queue(self, _):
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from apps.admin_panel.views import mdrt2027_admin as v

        pdf = SimpleUploadedFile(
            "r.pdf", b"%PDF-1.4 test", content_type="application/pdf"
        )
        with (
            tempfile.TemporaryDirectory() as media,
            override_settings(MEDIA_ROOT=media),
            patch(
                "apps.wa_agent_bot.services.message_sender.send_document_message",
                return_value={"success": False, "error": "offline"},
            ),
            patch(
                "apps.agents.services.brevo.email_service.send_generic",
                return_value=False,
            ),
        ):
            v.mdrt_report_send(
                self.admin(
                    "post",
                    "/x/",
                    {"pdf": pdf, "lang": "en", "whatsapp": "1", "email": "1"},
                ),
                self.j.pk,
            )
        self.assertFalse(self.j.events.filter(action="report_sent").exists())
        self.assertEqual(
            self.j.events.get(action="report_failed").data["whatsapp"], "offline"
        )
        q = json.loads(
            v.mdrt_report_queue(self.admin("get", "/x/", {"unsent": "1"})).content
        )
        self.assertEqual([r["id"] for r in q["rows"]], [self.j.pk])

    @patch(
        "apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1
    )
    def test_report_pdf_is_one_file_per_language(self, _):
        import os
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from apps.admin_panel.views import mdrt2027_admin as v

        with (
            tempfile.TemporaryDirectory() as media,
            override_settings(MEDIA_ROOT=media),
            patch(
                "apps.agents.services.brevo.email_service.send_generic",
                return_value=True,
            ),
        ):
            for body in (b"%PDF-1 first", b"%PDF-1 second"):
                pdf = SimpleUploadedFile("r.pdf", body, content_type="application/pdf")
                v.mdrt_report_send(
                    self.admin("post", "/x/", {"pdf": pdf, "lang": "hi", "email": "1"}),
                    self.j.pk,
                )
            folder = os.path.join(
                media, "app", "private", "mdrt_reports", str(self.j.pk)
            )
            self.assertEqual(os.listdir(folder), ["hi.pdf"])
            with open(os.path.join(folder, "hi.pdf"), "rb") as f:
                self.assertEqual(f.read(), b"%PDF-1 second")

    @patch("apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1)
    def test_bilingual_send_emails_english_and_chosen_language(self, _):
        import os
        import tempfile

        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.test import override_settings

        from apps.admin_panel.views import mdrt2027_admin as v

        with (
            tempfile.TemporaryDirectory() as media,
            override_settings(MEDIA_ROOT=media),
            patch("apps.agents.services.brevo.email_service.send_generic", return_value=True) as mail,
        ):
            r = v.mdrt_report_send(
                self.admin("post", "/x/", {
                    "pdf": SimpleUploadedFile("r.pdf", b"%PDF-1 hi", content_type="application/pdf"),
                    "pdf_en": SimpleUploadedFile("e.pdf", b"%PDF-1 en", content_type="application/pdf"),
                    "lang": "hi", "email": "1",
                }),
                self.j.pk,
            )
            files = [os.path.basename(c.kwargs["attachment_path"]) for c in mail.call_args_list]
        self.assertEqual(files, ["en.pdf", "hi.pdf"])
        self.assertEqual(json.loads(r.content)["result"]["email"], "sent")

    def test_admin_events_are_logged_past_the_visitor_cap(self):
        MdrtJourney.objects.filter(pk=self.j.pk).update(event_count=mdrt2027.MAX_EVENTS)
        self.j.refresh_from_db()
        mdrt2027.record(self.j, "done", "view", {})
        mdrt2027.record(self.j, "done", "report_sent", {"lang": "en"}, admin=True)
        self.assertEqual(
            list(self.j.events.values_list("action", flat=True)), ["report_sent"]
        )
        self.j.refresh_from_db()
        self.assertEqual(self.j.event_count, mdrt2027.MAX_EVENTS + 2)

    def test_concurrent_field_events_keep_each_others_values(self):
        j = MdrtJourney.objects.create(token="fresh" + TOKEN)
        a, b = (
            MdrtJourney.objects.get(pk=j.pk),
            MdrtJourney.objects.get(pk=j.pk),
        )  # two requests, same row
        mdrt2027.record(a, "details", "field", {"field": "name", "value": "Neha"})
        mdrt2027.record(
            b, "details", "field", {"field": "mobile", "value": "9876543210"}
        )
        j.refresh_from_db()
        self.assertEqual(
            (j.name, j.mobile, j.event_count, j.furthest_step),
            ("Neha", "9876543210", 2, "details"),
        )

    def test_first_events_racing_on_one_token_do_not_500(self):
        from unittest.mock import MagicMock

        new = "race" + TOKEN
        MdrtJourney.objects.create(token=new)  # the other request won the insert
        lost = MagicMock()
        lost.first.return_value = None
        with patch.object(MdrtJourney.objects, "filter", return_value=lost):
            r = self.track(new, "q1", "answer", {"current": "BM Club"})
        self.assertEqual(r.status_code, 200)
        j = MdrtJourney.objects.get(token=new)
        self.assertEqual((j.current_club, j.events.count()), ("BM Club", 1))

    def test_new_journeys_per_ip_are_limited_but_existing_ones_still_track(self):
        with patch("apps.wa_agent_bot.mdrt_views.NEW_JOURNEYS_PER_IP_HOUR", 2):
            codes = [self.track(f"ip{n}" + TOKEN).status_code for n in range(3)]
            self.assertEqual(codes, [200, 200, 429])
            self.assertEqual(self.track("ip0" + TOKEN, "q1").status_code, 200)
        self.assertFalse(MdrtJourney.objects.filter(token="ip2" + TOKEN).exists())

    def test_prune_deletes_only_old_unsubmitted_untouched_journeys(self):
        import datetime

        old = datetime.datetime.now() - datetime.timedelta(
            days=mdrt2027.JOURNEY_RETENTION_DAYS + 1
        )
        gone = MdrtJourney.objects.create(token="gone" + TOKEN)
        MdrtEvent.objects.create(journey=gone, step="landing", action="view")
        worked = MdrtJourney.objects.create(token="lead" + TOKEN, status="contacted")
        recent = MdrtJourney.objects.create(token="new" + TOKEN)
        MdrtJourney.objects.exclude(pk=recent.pk).update(
            updated_at=old
        )  # self.j (submitted) is old too
        self.assertEqual(mdrt2027.prune_abandoned(), 1)
        self.assertEqual(mdrt2027.prune_abandoned(), 0)  # safe to re-run
        self.assertEqual(
            set(MdrtJourney.objects.values_list("pk", flat=True)),
            {self.j.pk, worked.pk, recent.pk},
        )
        self.assertFalse(MdrtEvent.objects.filter(journey_id=gone.pk).exists())

    @patch(
        "apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1
    )
    def test_i18n_rejects_non_dict_body_and_caps_keys(self, _):
        from apps.admin_panel.views import mdrt2027_admin as v
        from apps.wa_agent_bot.services import mdrt2027_report as rep

        for body in ([], "x", {"lang": "gu", "keys": "abc"}):
            r = v.mdrt_report_i18n(
                self.admin(
                    "post", "/x/", json.dumps(body), content_type="application/json"
                )
            )
            self.assertEqual(r.status_code, 400, body)
        with patch.object(rep, "translate", return_value={}) as tr:
            body = {"lang": "gu", "keys": [f"Text {n}" for n in range(500)]}
            v.mdrt_report_i18n(
                self.admin(
                    "post", "/x/", json.dumps(body), content_type="application/json"
                )
            )
        self.assertEqual(
            len(tr.call_args[0][1]), v.MAX_I18N_KEYS + 3
        )  # + caption, subject, body

    def test_whatsapp_ref_expires_and_page_is_not_cached(self):
        import time

        from django.core import signing

        s = WaBotSession.objects.create(
            phone_number="919825099999", registration_data={"name": "Meena"}
        )
        ref = mdrt2027.sign_session(s.pk)
        r = Client().get("/LIC/MissionMDRT2027?r=" + ref)
        self.assertContains(r, "Meena")
        self.assertIn("no-store", r["Cache-Control"])
        self.assertIn("private", r["Cache-Control"])
        self.assertIsNone(
            mdrt2027.session_id_from(
                signing.Signer(salt=mdrt2027.SIGN_SALT).sign(str(s.pk))
            )
        )
        with patch(
            "django.core.signing.time.time",
            return_value=time.time() + mdrt2027.REF_MAX_AGE + 60,
        ):
            self.assertIsNone(mdrt2027.session_id_from(ref))
            self.assertNotContains(
                Client().get("/LIC/MissionMDRT2027?r=" + ref), "Meena"
            )

    def test_link_host_comes_from_the_site_url(self):
        with patch(
            "apps.wa_agent_bot.services.site_url.bot_site_url",
            return_value="https://www.example.org",
        ):
            for url in (
                "https://example.org/LIC/MissionMDRT2027",
                "https://www.example.org/LIC/MissionMDRT2027",
            ):
                s = WaBotSession.objects.create(phone_number=f"9198250{len(url):05d}")
                self.assertIn("?r=", mdrt2027.tag_link(f"Go {url}", s), url)
            self.assertNotIn(
                "?r=", mdrt2027.tag_link("https://evil.example/LIC/MissionMDRT2027", s)
            )

    def test_contact_errors_follow_field_checks(self):
        self.assertEqual(
            mdrt2027.contact_errors("Ravi", "9825012345", "r@x.in", "8XA"), {}
        )
        self.assertEqual(
            set(mdrt2027.contact_errors("R", "123", "bad", "")),
            {"name", "mobile", "email", "branch"},
        )

    def test_page_and_report_get_club_data_from_python(self):
        from apps.wa_agent_bot.services import mdrt2027_report as rep

        data = mdrt2027.script_data()
        mdrt = next(c for c in data["clubs"] if c["n"] == "MDRT")
        self.assertEqual((mdrt["fyp"], mdrt["fyc"], mdrt["or"]), (5210000, 1302500, 1))
        self.assertEqual([c["n"] for c in data["clubs"]], list(mdrt2027.CLUBS[1:]))
        self.assertEqual(rep.report_input(self.j)["clubs"], data["clubs"])
        self.assertContains(Client().get("/LIC/MissionMDRT2027"), '"monthShare"')

    @patch(
        "apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1
    )
    def test_dashboard_counts_gaps_and_date_range_in_the_database(self, _):
        import datetime

        from apps.admin_panel.views import mdrt2027_admin as v

        MdrtJourney.objects.create(
            token="g1" + TOKEN,
            missing=["Digitalization", "Digital Marketing"],
            source="whatsapp",
        )
        MdrtJourney.objects.create(token="g2" + TOKEN, missing=["Digital Marketing"])
        today = datetime.date.today().isoformat()
        with patch.object(v, "render", return_value=None) as render:
            v.mdrt_dashboard(self.admin("get", "/x/", {"from": today, "to": today}))
        ctx = render.call_args[0][2]
        self.assertEqual((ctx["total"], ctx["submitted"], ctx["whatsapp"]), (3, 1, 1))
        self.assertEqual(
            {r["label"]: r["n"] for r in ctx["missing"]},
            {"Digital Marketing": 2, "Digitalization": 1},
        )
        self.assertEqual(ctx["funnel"][-1]["n"], 1)
        with patch.object(v, "render", return_value=None) as render:
            yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
            v.mdrt_dashboard(self.admin("get", "/x/", {"to": yesterday}))
        self.assertEqual(render.call_args[0][2]["total"], 0)


class MdrtClaimFreebiesTests(TestCase):
    """New flow: name, email, branch, language (no mobile); the number arrives with the WhatsApp request."""

    def setUp(self):
        cache.clear()

    def submit(self, **data):
        base = {
            "name": "Kiran Shah",
            "email": "kiran@example.com",
            "branch": "88a",
            "lang": "hi",
            "current": "BM Club",
            "target": "MDRT",
            "avg": 30000,
        }
        return Client().post(
            "/LIC/MissionMDRT2027/track/",
            json.dumps(
                {
                    "t": TOKEN,
                    "step": "done",
                    "action": "submit",
                    "data": {**base, **data},
                }
            ),
            content_type="application/json",
        )

    def test_submit_without_mobile_returns_ref_and_saves_language(self):
        self.assertEqual(
            self.submit(lang="xx").json()["errors"], {"lang": "Choose a language"}
        )
        r = self.submit()
        j = MdrtJourney.objects.get(token=TOKEN)
        self.assertEqual(r.json()["ref"], mdrt2027.claim_code(j))
        self.assertRegex(r.json()["ref"], r"^MDRT-%04d-[0-9a-f]{8}$" % j.pk)
        self.assertEqual(
            (j.language, j.branch_code, j.mobile, j.furthest_step),
            ("hi", "88A", "", "done"),
        )

    def test_auto_reply_1_goes_as_a_picture_when_one_is_set(self):
        self.submit()
        j = MdrtJourney.objects.get(token=TOKEN)
        mdrt2027.SiteSetting.set_value(mdrt2027.REPLY_IMAGE_SETTINGS["mdrt_reply1"], "https://example.com/one.jpg")
        with (
            patch("apps.wa_agent_bot.services.message_sender.send_text_message", return_value={"success": True}) as txt,
            patch("apps.wa_agent_bot.services.message_sender.send_image_message", return_value={"success": True}) as img,
        ):
            mdrt2027.send_auto_reply(j, WaBotSession.objects.create(phone_number="919811122233"))
        self.assertEqual(img.call_args_list[0].args[1], "https://example.com/one.jpg")
        self.assertIn("Kiran", img.call_args_list[0].args[2])  # Message 1 is the caption
        self.assertIn("Stall", txt.call_args.args[1])  # no stall picture: Message 2 stays text

    def test_bot_links_whatsapp_number_by_ref_once(self):
        from apps.wa_agent_bot.services.state_machine import process_message

        self.submit()
        j = MdrtJourney.objects.get(token=TOKEN)
        first = WaBotSession.objects.create(phone_number="919811122233")
        mdrt2027.SiteSetting.set_value(
            mdrt2027.STALL_IMAGE_SETTING, "https://example.com/stall.jpg"
        )
        with (
            patch(
                "apps.wa_agent_bot.services.message_sender.send_text_message",
                return_value={"success": True},
            ) as txt,
            patch(
                "apps.wa_agent_bot.services.message_sender.send_image_message",
                return_value={"success": True},
            ) as img,
        ):
            # the short (sequential) code or a forged mac links nobody
            for forged in (f"Ref: MDRT-{j.pk:04d}", f"Ref: MDRT-{j.pk:04d}-00000000"):
                self.assertIsNone(mdrt2027.claim_from_whatsapp(first, forged))
            self.assertFalse(MdrtJourney.objects.get(pk=j.pk).mobile)
            reply = process_message(
                first, f"Namaste, please send my report.\nRef: {mdrt2027.claim_code(j)}"
            )
        self.assertEqual(reply, "")  # both messages were sent by the flow itself
        self.assertIn(
            "Kiran", txt.call_args[0][1]
        )  # Message 1 (Hindi chosen, no translation saved: English)
        self.assertEqual(
            img.call_args[0][1], "https://example.com/stall.jpg"
        )  # Message 2 with the stall picture
        self.assertEqual(j.events.get(action="auto_reply_sent").data["message2"], "ok")
        j.refresh_from_db()
        self.assertEqual((j.mobile, j.wa_session_id), ("9811122233", first.pk))
        self.assertTrue(j.events.filter(action="whatsapp_received").exists())
        code = f"Ref: {mdrt2027.claim_code(j)}"
        with patch("apps.wa_agent_bot.services.message_sender.send_text_message") as txt:
            # sent again from the same chat: no second auto-reply, the normal bot answers
            self.assertIsNone(mdrt2027.claim_from_whatsapp(first, code))
            # forwarded code: first number stays, nothing about the visitor is sent
            other = WaBotSession.objects.create(phone_number="919800000000")
            self.assertIsNone(mdrt2027.claim_from_whatsapp(other, code))
        txt.assert_not_called()
        self.assertEqual(j.events.filter(action="auto_reply_sent").count(), 1)
        j.refresh_from_db()
        self.assertEqual(j.mobile, "9811122233")
        self.assertTrue(j.events.filter(action="whatsapp_other_number").exists())
        self.assertIsNone(
            __import__(
                "apps.wa_agent_bot.services.mdrt2027", fromlist=["x"]
            ).claim_from_whatsapp(first, "hello")
        )


class MdrtStallDeskTests(TestCase):
    def setUp(self):
        cache.clear()
        self.done = MdrtJourney.objects.create(token=TOKEN, name="Meena Patel", email="m@example.com", branch_code="88A",
                                               target_club="MDRT", current_club="ZM Club", avg_fyp=30000, language="gu",
                                               submitted_at="2026-12-01 10:00:00", furthest_step="done", last_step="done")
        MdrtJourney.objects.create(token=TOKEN + "x", name="Meena Unfinished", target_club="MDRT")

    def req(self, method, path, data=None, **kw):
        r = getattr(RequestFactory(), method)(path, data or {}, **kw)
        r.session = {"admin_id": 1, "admin_role": "super"}
        return r

    @patch("apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1)
    def test_search_lists_only_submitted_and_no_event_logs(self, _):
        from apps.admin_panel.views import mdrt2027_admin as v

        MdrtEvent.objects.create(journey=self.done, step="done", action="report_sent")
        rows = json.loads(v.mdrt_desk_search(self.req("get", "/x/", {"q": "meena"})).content)["rows"]
        self.assertEqual([r["name"] for r in rows], ["Meena Patel"])
        self.assertNotIn("events", rows[0])
        self.assertTrue(rows[0]["sent"])
        self.assertEqual((rows[0]["language"], rows[0]["ready"], rows[0]["need"]), ("gu", True, 174))
        by_ref = json.loads(v.mdrt_desk_search(self.req("get", "/x/", {"q": f"MDRT-{self.done.pk:04d}"})).content)["rows"]
        self.assertEqual(len(by_ref), 1)
        tab = lambda sent: json.loads(v.mdrt_desk_search(self.req("get", "/x/", {"q": "meena", "sent": sent})).content)
        self.assertEqual(len(tab("1")["rows"]), 1)
        self.assertEqual(tab("0")["rows"], [])
        self.assertEqual(tab("0")["counts"], {"unsent": 0, "sent": 1})

    @patch("apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1)
    def test_desk_page_and_number_typed_at_desk(self, _):
        from django.contrib.messages.storage.fallback import FallbackStorage

        from apps.admin_panel.views import mdrt2027_admin as v

        page = self.req("get", "/x/")
        page._messages = FallbackStorage(page)
        self.assertContains(v.mdrt_desk(page), "Stall Desk")
        self.assertEqual(v.mdrt_desk_mobile(self.req("post", "/x/", {"mobile": "123"}), self.done.pk).status_code, 400)
        v.mdrt_desk_mobile(self.req("post", "/x/", {"mobile": "+91 98250 12345"}), self.done.pk)
        self.done.refresh_from_db()
        self.assertEqual(self.done.mobile, "9825012345")

    @patch("apps.admin_panel.views.mdrt2027_admin._get_admin_from_session", return_value=1)
    def test_bilingual_send_sends_english_then_chosen_language(self, _):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from apps.admin_panel.views import mdrt2027_admin as v

        self.done.mobile = "9825012345"
        self.done.save()
        pdf = lambda: SimpleUploadedFile("r.pdf", b"%PDF-1.4 x", content_type="application/pdf")
        with patch("apps.wa_agent_bot.services.message_sender.send_document_message", return_value={"success": True}) as wa:
            r = v.mdrt_report_send(self.req("post", "/x/", {"pdf": pdf(), "pdf_en": pdf(), "lang": "gu", "whatsapp": "1"}),
                                   self.done.pk)
        self.assertEqual(json.loads(r.content)["result"]["whatsapp"], "sent")
        names = [c[0][2] for c in wa.call_args_list]
        self.assertEqual(len(names), 2)
        self.assertTrue(names[0].endswith("_English.pdf"))
        self.assertEqual(self.done.events.get(action="report_sent").data["english"], "sent")
