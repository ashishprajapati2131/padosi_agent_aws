"""SMTP relay for Artha: token, server checks, delivery and the admin-facing error messages."""

import json
import smtplib
import socket
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.urls import reverse

RELAY = "apps.agents.views.mail_relay"
TOKEN = "relay-test-token-123456"
SMTP = {
    "host": "smtp.gmail.com",
    "port": 587,
    "username": "asha@gmail.com",
    "password": "app-password",
    "fromAddress": "asha@gmail.com",
    "fromName": "Asha",
}
PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("142.250.4.108", 587))]


@patch(f"{RELAY}._setting", lambda name: TOKEN)
@patch(f"{RELAY}.socket.getaddrinfo", return_value=PUBLIC)
class MailRelayTests(TestCase):
    def post(self, body, token=TOKEN):
        return self.client.post(
            reverse("agents:artha_mail_relay"),
            json.dumps(body),
            content_type="application/json",
            HTTP_X_RELAY_TOKEN=token,
        )

    def server(self):
        server = MagicMock()
        server.has_extn.return_value = True
        return server

    def test_needs_the_shared_token(self, _dns):
        with patch(f"{RELAY}.smtplib.SMTP") as smtp:
            wrong = self.post(
                {"smtp": SMTP, "verifyOnly": True}, token="wrong-token-abcd"
            )
            missing = self.post({"smtp": SMTP, "verifyOnly": True}, token="")
            with patch(f"{RELAY}._setting", lambda name: ""):
                unset = self.post({"smtp": SMTP, "verifyOnly": True})
        self.assertEqual(
            {wrong.status_code, missing.status_code, unset.status_code}, {403}
        )
        self.assertIn(
            "do not match: Artha's SMTP_RELAY_TOKEN ends …abcd (16 characters)",
            wrong.json()["message"],
        )
        self.assertNotIn(
            TOKEN[-4:], wrong.json()["message"]
        )  # our own token is never described
        self.assertIn("Artha sent no token", missing.json()["message"])
        self.assertIn(
            "ARTHA_MAIL_RELAY_TOKEN is not set on PadosiAgent", unset.json()["message"]
        )
        smtp.assert_not_called()

    def test_checks_the_login_over_starttls_and_sends_the_email(self, _dns):
        server = self.server()
        with patch(f"{RELAY}.smtplib.SMTP", return_value=server):
            check = self.post({"smtp": SMTP, "verifyOnly": True})
            sent = self.post(
                {
                    "smtp": SMTP,
                    "to": "lead@example.com",
                    "subject": "Cover",
                    "text": "Hello",
                }
            )
        self.assertEqual(
            check.json(), {"success": True, "message": "Logged in to smtp.gmail.com"}
        )
        server.starttls.assert_called()
        server.login.assert_called_with("asha@gmail.com", "app-password")
        msg = server.send_message.call_args.args[0]
        self.assertEqual(
            (msg["From"], msg["To"], msg["Subject"]),
            ("Asha <asha@gmail.com>", "lead@example.com", "Cover"),
        )
        self.assertEqual(sent.json()["messageId"], msg["Message-ID"])
        self.assertEqual(server.close.call_count, 2)

    def test_errors_say_what_to_fix(self, _dns):
        server = self.server()
        server.login.side_effect = smtplib.SMTPAuthenticationError(535, b"bad")
        cases = [
            (dict(SMTP), {"return_value": server}, "app password"),
            (dict(SMTP), {"side_effect": socket.timeout()}, "may block this port"),
            (
                dict(SMTP),
                {"side_effect": ConnectionRefusedError()},
                "refused the connection on port 587",
            ),
            (dict(SMTP, port=8080), {}, "Port must be a mail port"),
            (dict(SMTP, host="smtp gmail"), {}, "Mail server must be a name"),
        ]
        for smtp, behaviour, words in cases:
            with self.subTest(words), patch(f"{RELAY}.smtplib.SMTP", **behaviour):
                res = self.post({"smtp": smtp, "verifyOnly": True})
            self.assertEqual(res.status_code, 400)
            self.assertIn(words, res.json()["message"])
        server.close.assert_called()  # a refused login still closes the connection

    def test_never_reaches_our_own_network_or_sends_without_encryption(self, dns):
        dns.return_value = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 587))
        ]
        with patch(f"{RELAY}.smtplib.SMTP") as smtp:
            res = self.post({"smtp": SMTP, "verifyOnly": True})
        self.assertIn("not a public mail server", res.json()["message"])
        smtp.assert_not_called()

        dns.return_value = PUBLIC
        plain = self.server()
        plain.has_extn.return_value = False
        with patch(f"{RELAY}.smtplib.SMTP", return_value=plain):
            res = self.post({"smtp": SMTP, "verifyOnly": True})
        self.assertIn("no encrypted connection", res.json()["message"])
        plain.login.assert_not_called()

    def test_rejects_header_injection(self, _dns):
        with patch(f"{RELAY}.smtplib.SMTP") as smtp:
            res = self.post(
                {
                    "smtp": SMTP,
                    "to": "lead@example.com",
                    "subject": "Hi\r\nBcc: x@y.com",
                    "text": "x",
                }
            )
        self.assertIn("one line", res.json()["message"])
        smtp.assert_not_called()
