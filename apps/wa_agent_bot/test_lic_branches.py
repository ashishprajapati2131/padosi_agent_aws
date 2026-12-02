"""LIC branch list: lookup, admin upload, and the branch block in the LIAFI profile-reserved message."""

import io
import unittest
from unittest.mock import MagicMock, patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase

from apps.wa_agent_bot import test_liafi
from apps.wa_agent_bot.models import LicBranch
from apps.wa_agent_bot.services import liafi_flow, lic_branches

HEADER = "Branch Code,Branch Name,Division,Zone,Branch Incharge,Phone,Email\n"


def csv_file(text, name="branches.csv"):
    return SimpleUploadedFile(name, text.encode("utf-8"))


class LookupTests(TestCase):
    def test_list_from_the_lic_pdf_is_loaded(self):
        self.assertGreaterEqual(LicBranch.objects.count(), 2000)
        self.assertEqual(
            LicBranch.objects.get(code="90C").name, "INDIAN GLOBE CHAMBERS"
        )

    def test_spaces_dashes_and_case_do_not_matter(self):
        for typed in ("18A", "18a", " 18 A ", "18-a"):
            self.assertEqual(lic_branches.find(typed).name, "BUNDI", typed)
        self.assertIsNone(lic_branches.find("NOPE99"))
        self.assertIsNone(lic_branches.find(""))


class UploadTests(TestCase):
    def test_adds_updates_and_reports_skipped_rows(self):
        LicBranch.objects.filter(code__in=["X1", "X2", "X3"]).delete()
        LicBranch.objects.create(code="X1", name="OLD NAME", division="D")
        LicBranch.objects.create(code="X2", name="SAME", division="D")
        result = lic_branches.import_file(
            csv_file(
                "  branch code ,BRANCH NAME,Division\n"
                "x1,NEW NAME,D\n"  # updated (code normalised)
                "X2,SAME,D\n"  # unchanged
                "X 3,THIRD,E\n"  # added as X3
                ",NO CODE,F\n"  # skipped
                "X4,,G\n"  # skipped: no name
                "X3,AGAIN,H\n"  # skipped: twice in the file
                ",,\n"
            )
        )  # blank line ignored
        self.assertEqual(
            (result["added"], result["updated"], result["unchanged"]), (1, 1, 1)
        )
        self.assertEqual(len(result["skipped"]), 3)
        self.assertIn("row 5: no branch code", result["skipped"])
        self.assertEqual(LicBranch.objects.get(code="X1").name, "NEW NAME")
        self.assertEqual(LicBranch.objects.get(code="X3").name, "THIRD")

    def test_excel_file(self):
        from openpyxl import Workbook

        book = Workbook()
        book.active.append(["Branch Code", "Branch Name", "Zone"])
        book.active.append(["XL1", "EXCEL BRANCH", "WESTERN ZONE"])
        data = io.BytesIO()
        book.save(data)
        result = lic_branches.import_file(SimpleUploadedFile("b.xlsx", data.getvalue()))
        self.assertEqual(result["added"], 1)
        self.assertEqual(LicBranch.objects.get(code="XL1").zone, "WESTERN ZONE")

    def test_missing_columns_and_wrong_type_are_refused(self):
        with self.assertRaisesRegex(ValueError, "Branch Code"):
            lic_branches.import_file(csv_file("Name,Zone\nA,B\n"))
        with self.assertRaisesRegex(ValueError, ".csv or .xlsx"):
            lic_branches.import_file(csv_file(HEADER, "branches.pdf"))

    def test_admin_page_uploads_and_searches(self):
        from django.contrib.messages.storage.fallback import FallbackStorage

        from apps.admin_panel.views import wa_bot_admin

        def call(request):
            request.session = {}
            request._messages = FallbackStorage(request)
            with (
                patch.object(wa_bot_admin, "_get_admin_from_session", return_value=1),
                patch.object(wa_bot_admin, "_log_admin_action"),
            ):
                return wa_bot_admin.wa_bot_lic_branches(request), [
                    str(m) for m in request._messages
                ]

        response, notes = call(
            RequestFactory().post(
                "/admin/whatsapp/lic-branches/",
                {
                    "branch_file": csv_file(
                        HEADER + "ADM1,ADMIN BRANCH,DIV,ZONE,MR X,0123,bo@x\n"
                    )
                },
            )
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn("1 added", notes[0])
        response, _ = call(
            RequestFactory().get("/admin/whatsapp/lic-branches/", {"q": "adm 1"})
        )
        self.assertContains(response, "ADMIN BRANCH")
        response, _ = call(
            RequestFactory().get("/admin/whatsapp/lic-branches/", {"sample": "1"})
        )
        self.assertTrue(
            response.content.decode("utf-8").startswith("Branch Code,Branch Name")
        )


class BranchInMessageTests(unittest.TestCase):
    setUp = test_liafi.LiafiFlowTests.setUp
    say = test_liafi.LiafiFlowTests.say
    FORM = "full_name: Ramesh Patel\nemail: ramesh@example.com\nbranch_code: {code}"

    def _register(self, code, branch):
        agent = MagicMock(
            fullname="Ramesh Patel",
            registration_draft={},
            state_code="ap",
            agent_slug="ramesh-patel",
        )

        def fake_link(session, plan_key):
            session.registration_data["payment_link"] = "https://rzp.io/l/abc"
            return {
                "success": True,
                "agent": agent,
                "payment_link": "https://rzp.io/l/abc",
            }

        with (
            patch("apps.agents.models.Agent.objects") as agents,
            patch(
                "apps.wa_agent_bot.services.payment_service.create_plan_payment_link",
                side_effect=fake_link,
            ),
            patch.object(lic_branches, "find", return_value=branch),
        ):
            agents.filter.return_value.exclude.return_value.exists.return_value = False
            agents.filter.return_value.exclude.return_value.count.return_value = 0
            self.say("LIAFI")
            self.say("menu:1")
            reply = self.say(self.FORM.format(code=code))
        return reply, agent

    def test_known_code_shows_the_branch_details(self):
        branch = LicBranch(
            code="821",
            name="BHUJ",
            division="RAJKOT",
            zone="WESTERN ZONE",
            incharge="SRI Y J MANDIYA-BM",
            phone="",
        )
        reply, agent = self._register("821", branch)
        self.assertIn("Your LIC Branch", reply)
        self.assertIn("Branch: *BHUJ* (821)", reply)
        self.assertIn("Division: RAJKOT", reply)
        self.assertNotIn("Phone:", reply)  # empty values leave no blank line
        self.assertEqual(
            agent.registration_draft["liafi"]["lic_branch"]["name"], "BHUJ"
        )
        self.assertIn("https://rzp.io/l/abc", reply)  # payment link still there

    def test_unknown_code_is_accepted_without_details(self):
        reply, agent = self._register("ZZ999", None)
        self.assertNotIn("Your LIC Branch", reply)
        self.assertEqual(agent.registration_draft["liafi"]["branch_code"], "ZZ999")
        self.assertNotIn("lic_branch", agent.registration_draft["liafi"])

    def test_question_and_form_say_lic(self):
        self.assertIn("LIC", liafi_flow._t("gu", "askBranch"))
        self.assertNotIn("LIAFI", liafi_flow._t("en", "askBranch"))
        labels = [
            c.get("label")
            for c in liafi_flow.FORM_DEFINITION["screens"][0]["components"]
        ]
        self.assertIn("LIC branch code", labels)
