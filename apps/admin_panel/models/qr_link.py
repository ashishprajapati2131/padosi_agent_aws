"""Dynamic QR: the printed QR holds /go/<code>/, the admin can change where it sends people any time."""

import secrets
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from django.db import models


def _new_code():
    return secrets.token_urlsafe(6)  # 6 bytes -> 8 chars


class QrLink(models.Model):
    code = models.CharField(max_length=16, unique=True, default=_new_code)
    title = models.CharField(max_length=120)
    target_url = models.CharField(max_length=1000)
    pre_text = models.TextField(blank=True, default="")
    is_active = models.BooleanField(default=True)
    scan_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "qr_links"
        ordering = ["-created_at"]

    def __str__(self):
        return self.title

    @property
    def destination(self):
        """target_url with pre_text added as ?text= (what wa.me / api.whatsapp.com read as the typed message)."""
        if not self.pre_text:
            return self.target_url
        parts = urlsplit(self.target_url)
        query = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k != "text"
        ]
        query.append(("text", self.pre_text))
        return urlunsplit(parts._replace(query=urlencode(query, quote_via=quote)))  # %20 not +: WhatsApp shows + literally
