"""HTML pages get the site-wide Content-Security-Policy (padosi_agent.middleware.SEOMiddleware)."""

from django.test import TestCase
from django.urls import reverse


class ContentSecurityPolicyTests(TestCase):
    def test_html_pages_get_the_base_policy(self):
        csp = self.client.get(reverse("home:about"))["Content-Security-Policy"]
        for part in (
            "base-uri 'self'",
            "object-src 'none'",
            "connect-src 'self' https: wss:",
        ):
            self.assertIn(part, csp)
        self.assertNotIn("http:", csp.replace("https:", ""))  # no plain-http loads
