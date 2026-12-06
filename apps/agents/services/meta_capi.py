"""Meta Conversions API: the server's copy of a Pixel event.

Ad blockers, a closed tab or a payment finished by the Razorpay webhook never reach the browser
pixel; this sends the event from the server instead. A browser event with the same event_id is
counted once by Meta. Off unless META_PIXEL_ID and META_CAPI_TOKEN are set. Never raises and never
blocks the request: the call runs in a background thread after the transaction commits.
"""

import hashlib
import logging
import re
import threading
import time

import requests
from django.conf import settings
from django.db import transaction

logger = logging.getLogger(__name__)

GRAPH_URL = "https://graph.facebook.com/v24.0/{pixel}/events"
TIMEOUT = 10


def enabled():
    pixel = getattr(settings, "META_PIXEL_ID", "") or ""
    return pixel.isdigit() and bool(getattr(settings, "META_CAPI_TOKEN", ""))


def _sha(value):
    return hashlib.sha256(value.encode()).hexdigest()


def user_data(request=None, email="", phone="", pincode="", external_id=None):
    """Meta user_data: contact fields normalised and SHA-256 hashed; click ids and IP as they are."""
    data = {"country": [_sha("in")]}
    email = (email or "").strip().lower()
    phone = re.sub(r"\D", "", str(phone or ""))[-10:]
    pincode = re.sub(r"\D", "", str(pincode or ""))
    if email:
        data["em"] = [_sha(email)]
    if len(phone) == 10:
        data["ph"] = [_sha("91" + phone)]
    if len(pincode) == 6:
        data["zp"] = [_sha(pincode)]
    if external_id:
        data["external_id"] = [_sha(str(external_id))]
    if request is not None:
        from apps.admin_panel.middleware import ThreatMonitorMiddleware

        ip = ThreatMonitorMiddleware.get_client_ip(request)
        if ip:
            data["client_ip_address"] = ip
        agent = request.META.get("HTTP_USER_AGENT", "")
        if agent:
            data["client_user_agent"] = agent[:500]
        for cookie in ("_fbp", "_fbc"):
            value = request.COOKIES.get(cookie, "")
            if value:
                data[cookie[1:]] = value[:255]
    return data


def payload(event_name, event_id, user, custom_data=None, source_url=""):
    event = {
        "event_name": event_name,
        "event_time": int(time.time()),
        "event_id": event_id,
        "action_source": "website",
        "user_data": user,
    }
    if source_url:
        event["event_source_url"] = source_url
    if custom_data:
        event["custom_data"] = custom_data
    body = {"data": [event]}
    test_code = getattr(settings, "META_CAPI_TEST_CODE", "")
    if test_code:
        body["test_event_code"] = test_code
    return body


def _post(body, event_name, event_id):
    try:
        response = requests.post(
            GRAPH_URL.format(pixel=settings.META_PIXEL_ID),
            params={"access_token": settings.META_CAPI_TOKEN},
            json=body,
            timeout=TIMEOUT,
        )
        if response.status_code >= 400:
            # Meta's error text only: it names the field, never echoes the hashed user data.
            logger.warning(
                "Meta CAPI %s %s rejected (%s): %s",
                event_name,
                event_id,
                response.status_code,
                response.text[:300],
            )
    except requests.RequestException as exc:
        logger.warning(
            "Meta CAPI %s %s failed: %s", event_name, event_id, type(exc).__name__
        )


def send(event_name, event_id, user, custom_data=None, request=None):
    """Queue one event: sent in a thread once the current transaction (if any) commits."""
    if not enabled() or not event_id:
        return
    try:
        source_url = ""
        if request is not None:
            source_url = request.META.get("HTTP_REFERER") or request.build_absolute_uri()
        body = payload(event_name, str(event_id), user, custom_data, source_url[:1000])
        transaction.on_commit(
            lambda: threading.Thread(
                target=_post, args=(body, event_name, event_id), daemon=True
            ).start()
        )
    except Exception:  # tracking must never break a signup or a payment
        logger.exception("Meta CAPI %s %s not queued", event_name, event_id)


def initiate_checkout(request, order_id, amount_paise, email="", phone=""):
    """InitiateCheckout for a new Razorpay order: who reached payment, even if they never pay."""
    if not enabled():
        return
    try:
        user = getattr(request, "user", None)
        if not email and user is not None and user.is_authenticated:
            email = user.email
        user = user_data(request, email=email, phone=phone)
    except Exception:  # it runs inside order creation: a tracking bug must not fail checkout
        logger.exception("Meta CAPI InitiateCheckout %s skipped", order_id)
        return
    send(
        "InitiateCheckout",
        f"CHK_{order_id}",
        user,
        {"value": int(amount_paise) / 100, "currency": "INR"},
        request=request,
    )


def purchase_data(value, content_name):
    return {
        "value": float(value),
        "currency": "INR",
        "content_name": str(content_name or ""),
    }
