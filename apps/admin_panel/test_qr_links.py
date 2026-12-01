"""Dynamic QR links: run with  python manage.py test apps.admin_panel.test_qr_links"""

from unittest.mock import patch

from django.contrib.messages.storage.fallback import FallbackStorage
from django.test import RequestFactory, TestCase

from apps.admin_panel.models.qr_link import QrLink
from apps.admin_panel.views import qr_links


class QrLinkTests(TestCase):
    def _save(self, data):
        req = RequestFactory().post("/admin/qr-links/save/", data)
        req.session = {}
        req._messages = FallbackStorage(req)
        with patch.object(qr_links, "_get_admin_from_session", return_value=1):
            return qr_links.qr_links_save(req)

    def test_destination_adds_pre_text(self):
        link = QrLink(
            target_url="https://wa.me/919876543210?text=old&x=1",
            pre_text="Hi there & hello",
        )
        self.assertEqual(
            link.destination,
            "https://wa.me/919876543210?x=1&text=Hi%20there%20%26%20hello",
        )
        self.assertEqual(
            QrLink(target_url="https://a.com/p", pre_text="").destination,
            "https://a.com/p",
        )

    def test_create_then_change_keeps_code_and_redirects_to_new_link(self):
        self._save({"title": "Poster", "target_url": "https://a.com/", "pre_text": ""})
        link = QrLink.objects.get()
        code = link.code
        self._save(
            {
                "id": link.id,
                "title": "Poster",
                "target_url": "https://wa.me/91999",
                "pre_text": "Hi",
            }
        )
        link.refresh_from_db()
        self.assertEqual(link.code, code)

        resp = self.client.get(f"/go/{code}/")
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(resp["Location"], "https://wa.me/91999?text=Hi")
        self.assertIn("no-store", resp["Cache-Control"])
        link.refresh_from_db()
        self.assertEqual(link.scan_count, 1)

    def test_rejects_non_web_links(self):
        for bad in (
            "javascript:alert(1)",
            "ftp://x.com",
            "wa.me/91999",
            "",
            "http://a.com/",  # https only now
            "https://",
            "https:///path",
            "https://a.com/x y",
            "https://a.com/\x00",
            "https://a.com/\u200b",
        ):
            self._save({"title": "X", "target_url": bad})
        self.assertFalse(QrLink.objects.exists())

    def test_non_numeric_id_is_404_not_500(self):
        from django.http import Http404

        with self.assertRaises(Http404):
            self._save({"id": "abc", "title": "X", "target_url": "https://a.com/"})

    def test_printed_url_uses_site_url_not_request_host(self):
        link = QrLink.objects.create(title="P", target_url="https://a.com/")
        req = RequestFactory().get("/admin/qr-links/", HTTP_HOST="evil.example")
        req.session = {}
        with patch.object(qr_links, "_get_admin_from_session", return_value=1), patch.object(
            qr_links, "bot_site_url", return_value="https://padosiagent.com"
        ), patch.object(qr_links, "render") as render:
            qr_links.qr_links_index(req)
        links = render.call_args[0][2]["links"]
        self.assertEqual(links[0].qr_url, f"https://padosiagent.com/go/{link.code}/")

    def test_head_and_preview_bots_redirect_without_counting(self):
        link = QrLink.objects.create(title="P", target_url="https://a.com/")
        url = f"/go/{link.code}/"
        self.assertEqual(self.client.head(url).status_code, 302)
        for ua in ("WhatsApp/2.23", "facebookexternalhit/1.1", "Slackbot-LinkExpanding", "SomePreview"):
            self.assertEqual(self.client.get(url, HTTP_USER_AGENT=ua).status_code, 302)
        link.refresh_from_db()
        self.assertEqual(link.scan_count, 0)
        self.client.get(url, HTTP_USER_AGENT="Mozilla/5.0 (Linux; Android 14)")
        link.refresh_from_db()
        self.assertEqual(link.scan_count, 1)

    def test_new_code_is_eight_chars(self):
        from apps.admin_panel.models.qr_link import _new_code

        self.assertEqual(len(_new_code()), 8)

    def test_inactive_or_unknown_code_is_404(self):
        link = QrLink.objects.create(
            title="Off", target_url="https://a.com/", is_active=False
        )
        self.assertEqual(self.client.get(f"/go/{link.code}/").status_code, 404)
        self.assertEqual(self.client.get("/go/nope/").status_code, 404)
