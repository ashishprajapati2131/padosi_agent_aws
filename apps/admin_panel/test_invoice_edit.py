"""Admin → Invoices → Edit: correct the number, client details or amounts, and rebuild the PDF."""

from decimal import Decimal
from unittest.mock import patch

from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase

from apps.admin_panel.views import invoices as views
from apps.agents.models import Agent, Invoice


class InvoiceEditTests(TestCase):
    def setUp(self):
        self.agent = Agent.objects.create(
            fullname="Test", email="t@example.com", mobile="9800000051", status="active"
        )
        self.invoice = self._invoice("PA/26-27/00072")

    def _invoice(self, number):
        return Invoice.objects.create(
            invoice_number=number,
            agent=self.agent,
            agent_name="Test",
            agent_email="t@example.com",
            plan_name="Professional's Plan",
            plan_type="professional",
            base_amount=Decimal("14999.15"),
            gst_amount=Decimal("2699.85"),
            total_amount=Decimal("17699.00"),
            discount_folder="no_discount",
            pdf_path="invoices/no_discount/PA/26-27/00072.pdf",
            synced_to_sheet=True,
        )

    def _request(self, method="get", data=None, admin=1):
        req = getattr(RequestFactory(), method)(
            f"/admin/invoices/{self.invoice.pk}/edit/", data or {}
        )
        req.session = {}
        req._messages = FallbackStorage(req)
        with (
            patch.object(views, "_get_admin_from_session", return_value=admin),
            patch.object(
                views.InvoiceService,
                "generate_pdf",
                side_effect=lambda inv: (
                    f"invoices/no_discount/{inv.invoice_number}.pdf"
                ),
            ) as pdf,
        ):
            response = views.edit_invoice(req, self.invoice.pk)
        return response, pdf

    def _form(self, **changes):
        form = {
            f: str(getattr(self.invoice, f) or "")
            for f in views.EDITABLE_INVOICE_FIELDS
        }
        form.update(changes)
        return form

    def test_renumber_rebuilds_the_pdf_and_resyncs(self):
        response, pdf = self._request(
            "post", self._form(invoice_number="PA/26-27/00071", agent_name="Parth")
        )
        self.assertEqual(response.status_code, 302)
        self.invoice.refresh_from_db()
        self.assertEqual(
            (self.invoice.invoice_number, self.invoice.agent_name),
            ("PA/26-27/00071", "Parth"),
        )
        self.assertEqual(
            self.invoice.pdf_path, "invoices/no_discount/PA/26-27/00071.pdf"
        )  # new file served
        self.assertFalse(self.invoice.synced_to_sheet)
        pdf.assert_called_once()

    def test_number_used_by_another_invoice_is_refused(self):
        self._invoice("PA/26-27/00071")
        response, pdf = self._request(
            "post", self._form(invoice_number="PA/26-27/00071")
        )
        self.assertEqual(response.status_code, 400)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.invoice_number, "PA/26-27/00072")
        pdf.assert_not_called()

    def test_amounts_must_add_up(self):
        response, _ = self._request("post", self._form(total_amount="20000"))
        self.assertEqual(response.status_code, 400)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.total_amount, Decimal("17699.00"))

    def test_needs_admin_login(self):
        response, _ = self._request(admin=None)
        self.assertEqual(response.status_code, 302)

    def test_form_opens_for_an_invoice_whose_agent_was_deleted(self):
        from django.db import connection

        with (
            connection.cursor() as cursor
        ):  # deleted outside Django, as on the live site: the invoice stays
            cursor.execute("DELETE FROM agents WHERE id = %s", [self.agent.pk])
        response, _ = self._request()
        self.assertContains(response, "no longer exists")
        self.assertContains(response, "PA/26-27/00072")


class InvoiceSheetSyncTests(TestCase):
    """The Google Sheet gets the Drive copy only, plus edit details; script errors are not 'synced'."""

    def setUp(self):
        agent = Agent.objects.create(fullname="Test", email="s@example.com", mobile="9800000052", status="active")
        self.invoice = Invoice.objects.create(
            invoice_number="PA/26-27/00071", agent=agent, agent_name="Test", agent_email="s@example.com",
            plan_name="Plan", plan_type="professional", base_amount=Decimal("100"), gst_amount=Decimal("18"),
            total_amount=Decimal("118"), discount_folder="no_discount", pdf_path="invoices/x/PA/26-27/00071.pdf")

    def _sync(self, answer, **kw):
        from apps.agents.services.invoice import InvoiceService

        response = type("R", (), {"status_code": 200, "text": "{}", "json": lambda self: answer})()
        with patch("apps.agents.services.invoice.SiteSetting.get_value",
                   return_value="https://script.google.com/macros/s/abc/exec"), \
                patch("apps.agents.services.invoice.requests.post", return_value=response) as post:
            ok = InvoiceService().sync_to_google_sheet(self.invoice, **kw)
        return ok, post.call_args[1]["json"]

    def test_no_private_site_link_and_edit_details_are_sent(self):
        ok, payload = self._sync({"status": "success", "drive_url": "https://drive.google.com/x"},
                                 edit_note="Edited: number 72 → 71", previous_invoice_number="PA/26-27/00072")
        self.assertTrue(ok)
        self.assertEqual(payload["pdf_url"], "")
        self.assertNotIn("/media/app/private/", str(payload))
        self.assertEqual(payload["invoice_edit"], "Edited: number 72 → 71")
        self.assertEqual(payload["previous_invoice_number"], "PA/26-27/00072")

    def test_script_error_is_not_counted_as_synced(self):
        ok, _ = self._sync({"status": "error", "message": "Unauthorized"})
        self.assertFalse(ok)
        self.invoice.refresh_from_db()
        self.assertFalse(self.invoice.synced_to_sheet)

    def test_edit_page_sends_the_edit_note_and_old_number(self):
        from apps.admin_panel.views import invoices as views

        req = RequestFactory().post(f"/admin/invoices/{self.invoice.pk}/edit/", {
            **{f: str(getattr(self.invoice, f) or "") for f in views.EDITABLE_INVOICE_FIELDS},
            "invoice_number": "PA/26-27/00070"})
        req.session = {}
        req._messages = FallbackStorage(req)
        with patch.object(views, "_get_admin_from_session", return_value=1), \
                patch.object(views.InvoiceService, "generate_pdf", return_value="invoices/x/PA/26-27/00070.pdf"), \
                patch.object(views.InvoiceService, "sync_to_google_sheet", return_value=True) as sync:
            views.edit_invoice(req, self.invoice.pk)
        self.assertEqual(sync.call_args.kwargs["previous_invoice_number"], "PA/26-27/00071")
        self.assertIn("PA/26-27/00071 → PA/26-27/00070", sync.call_args.kwargs["edit_note"])


class PrivateFileCacheTests(TestCase):
    def test_private_invoice_pdf_is_never_cached(self):
        import os
        import tempfile

        from django.conf import settings
        from django.test import override_settings

        with tempfile.TemporaryDirectory() as media:
            folder = os.path.join(media, "app", "private", "invoices")
            os.makedirs(folder)
            with open(os.path.join(folder, "x.pdf"), "wb") as f:
                f.write(b"%PDF")
            with override_settings(MEDIA_ROOT=media), \
                    patch("apps.wholesale.adapters.auth_bridge.admin_session_has_permission", return_value=True):
                from apps.agents.views.dashboard_settings import serve_private_file

                req = RequestFactory().get("/media/app/private/invoices/x.pdf")
                req.user = type("U", (), {"is_authenticated": False})()
                req.session = {}
                response = serve_private_file(req, "invoices/x.pdf")
                response.close()
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("private", response["Cache-Control"])


class InvoiceDeleteTests(TestCase):
    def setUp(self):
        import shutil
        import tempfile

        from django.test import override_settings

        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, True)
        media_setting = override_settings(MEDIA_ROOT=media)
        media_setting.enable()
        self.addCleanup(media_setting.disable)
        self.media = media
        from apps.home.models.site_setting import SiteSetting

        SiteSetting.flush_cache()
        self.addCleanup(SiteSetting.flush_cache)
        self.agent = Agent.objects.create(fullname="Test", email="d@example.com", mobile="9800000053",
                                          status="active")
        self.invoice = Invoice.objects.create(
            invoice_number="PA/26-27/00072", agent=self.agent, agent_name="Test", agent_email="d@example.com",
            plan_name="Plan", plan_type="professional", base_amount=Decimal("100"), gst_amount=Decimal("18"),
            total_amount=Decimal("118"), discount_folder="no_discount", razorpay_payment_id="pay_TESTDEL1")

    def _delete(self, typed):
        req = RequestFactory().post(f"/admin/invoices/{self.invoice.pk}/delete/", {"confirm_number": typed})
        req.session = {}
        req._messages = FallbackStorage(req)
        with patch.object(views, "_get_admin_from_session", return_value=1):
            views.delete_invoice(req, self.invoice.pk)
        return [str(m) for m in req._messages]

    def _drop_agent(self):
        from django.db import connection

        with connection.cursor() as cursor:  # as on the live site: deleted outside Django
            cursor.execute("DELETE FROM agents WHERE id = %s", [self.agent.pk])

    def test_wrong_number_typed_keeps_it(self):
        self._drop_agent()
        self._delete("PA/26-27/0007")
        self.assertTrue(Invoice.objects.filter(pk=self.invoice.pk).exists())

    def test_test_invoice_of_a_deleted_agent_is_deleted_and_logged(self):
        from apps.admin_panel.models import AdminActivityLog

        self._drop_agent()
        notes = self._delete("PA/26-27/00072")
        self.assertFalse(Invoice.objects.filter(pk=self.invoice.pk).exists())
        self.assertIn("next new invoice", notes[-1])
        log = AdminActivityLog.objects.filter(action="delete_invoice").last()
        self.assertIsNotNone(log)

    def test_paid_invoice_is_deleted_backed_up_and_never_recreated(self):
        import datetime
        import json
        import os

        from apps.agents.models import AgentSubscription
        from apps.agents.services.background_jobs import retry_missing_invoices

        self.invoice.razorpay_payment_id = "pay_RealDel1234567"
        self.invoice.pdf_path = "invoices/no_discount/PA/26-27/00072.pdf"
        self.invoice.save()
        pdf_dir = os.path.join(self.media, "app", "private", "invoices", "no_discount", "PA", "26-27")
        os.makedirs(pdf_dir)
        with open(os.path.join(pdf_dir, "00072.pdf"), "wb") as f:
            f.write(b"%PDF-1.4 invoice")
        AgentSubscription.objects.create(
            agent=self.agent, selected_plan="Plan", registration_amount=Decimal("118"), payment_status="completed",
            status="active", razorpay_payment_id="pay_RealDel1234567",
            starts_at=datetime.datetime.now() - datetime.timedelta(hours=1))

        notes = self._delete("PA/26-27/00072")
        self.assertFalse(Invoice.objects.filter(pk=self.invoice.pk).exists())
        self.assertIn("Backup", notes[-1])
        # Backup: details + PDF in invoices/deleted/<time>_<number>/
        deleted = os.path.join(self.media, "app", "private", "invoices", "deleted")
        (backup,) = os.listdir(deleted)
        with open(os.path.join(deleted, backup, "invoice.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["invoice_number"], "PA/26-27/00072")
        with open(os.path.join(deleted, backup, "PA-26-27-00072.pdf"), "rb") as f:
            self.assertEqual(f.read(), b"%PDF-1.4 invoice")
        # The hourly job does not bring it back (nor re-email the agent).
        self.assertEqual(retry_missing_invoices(days=7, min_age_minutes=0), 0)
