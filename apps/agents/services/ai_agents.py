"""AI agents from Artha: one hiring path for purchases, growth plans and admin assigns.

request_hire() writes a 'pending' ArthaAgentHire (outbox row) in the caller's transaction and
sends it to Artha after commit, in a thread. Every send carries the row's request_id, so a
retry (thread, background job, admin) can never create or charge a second hire. When the agent
already runs for that customer Artha answers 409 with the running hire id, and we renew it.
The 'artha-ai-agents-sync' background job retries pending rows with backoff and pulls status
and expiry changes from Artha.
"""

import datetime
import logging
import threading
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections, transaction

from apps.agents.services import artha_client
from apps.agents.services.artha_client import ArthaError
from apps.agents.services.artha_keys import seal

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 8
BACKOFF_MINUTES = (5, 15, 60, 180, 360, 720, 1440)
SYNC_CURSOR_KEY = "artha:hires:updated-since"
CATALOG_CACHE_KEY = "artha:public-catalog"
CATALOG_TTL = 5 * 60
PRICING_SETTING_KEY = "ai_agents_pricing"
SELF_HIRE_FLAG = "ai_agents_self_hire"

# Growth plan feature -> Artha `limits` key (shown next to usage, never enforced).
LIMIT_KEYS = {"vaani": "callMinutes", "arjun": "dailyLeads"}
# Which limits apply to which Artha agent (shown next to usage, never enforced).
LIMIT_AGENTS = {
    "dailyLeads": ("sales", "team"),
    "cycleLeads": ("sales", "team"),
    "callMinutes": ("calling", "team"),
}
LIMIT_LABELS = {"dailyLeads": "leads a day", "cycleLeads": "leads per 30 days", "callMinutes": "call minutes per 30 days"}
MAX_LIMIT = 1000000


def limits_for(artha_agent_id, values):
    """Only the limits that apply to this agent, as whole numbers > 0: {"dailyLeads": 50}."""
    result = {}
    for key, agents in LIMIT_AGENTS.items():
        try:
            number = int((values or {}).get(key) or 0)
        except (TypeError, ValueError):
            number = 0
        if artha_agent_id in agents and 0 < number <= MAX_LIMIT:
            result[key] = number
    return result
NO_PRICES = {"agents": [], "plans": []}

def self_hire_enabled():
    from apps.admin_panel.services.feature_flags import is_feature_enabled

    return is_feature_enabled(SELF_HIRE_FLAG, False)


def external_id(agent):
    return f"padosi-agent-{agent.pk}"


# ── outbox ──


def request_hire(
    agent,
    artha_agent_id,
    days,
    source,
    request_id,
    limits=None,
    order=None,
    admin_id=None,
    send=True,
):
    """Create the pending hire for request_id (once) and send it to Artha after commit.

    Returns (hire, created). Calling it again with the same request_id returns the first row.
    send=False leaves sending to the caller (send_in_background for a batch) or the sync job.
    """
    from apps.agents.models import ArthaAgentHire

    if artha_agent_id not in artha_client.ARTHA_AGENT_IDS:
        raise ValueError(f"Unknown Artha agent id: {artha_agent_id}")
    days = int(days)
    if days < 1:
        raise ValueError("days must be at least 1")
    hire, created = ArthaAgentHire.objects.get_or_create(
        request_id=request_id,
        defaults=dict(
            agent=agent,
            artha_agent_id=artha_agent_id,
            days=days,
            source=source,
            limits=limits or {},
            order=order,
            assigned_by_admin_id=admin_id,
        ),
    )
    if created and send:
        transaction.on_commit(lambda: _start(hire.pk))
    return hire, created


def send_in_background(hire_ids):
    """After commit, send a batch of hires one by one in a single thread (not one thread each)."""
    hire_ids = list(hire_ids)

    def run():
        for hire_id in hire_ids:
            _send_in_thread(hire_id)

    if hire_ids:
        transaction.on_commit(
            lambda: threading.Thread(target=run, daemon=False, name="artha-hire-batch").start()
        )


GRANT_MAX_AGENTS = 500


def grant_hires(agents, artha_agent_ids, days, source, batch_id, admin_id=None, limits=None):
    """Give AI agents to many insurance agents (admin grant or free trial). Idempotent per batch.

    Skips an agent that already has that AI agent active or waiting, so nobody is charged twice.
    Returns (created hires, [(agent, artha_agent_id, reason)] skipped).
    """
    from apps.agents.models import ArthaAgentHire

    held = set(
        ArthaAgentHire.objects.filter(
            agent__in=agents, artha_agent_id__in=artha_agent_ids, status__in=("pending", "active")
        ).values_list("agent_id", "artha_agent_id")
    )
    created, skipped = [], []
    with transaction.atomic():
        for agent in agents:
            for artha_id in artha_agent_ids:
                if (agent.pk, artha_id) in held:
                    skipped.append((agent, artha_id, "already has it"))
                    continue
                hire, new = request_hire(
                    agent, artha_id, days, source, f"grant-{batch_id}-{agent.pk}-{artha_id}",
                    limits=limits_for(artha_id, limits), admin_id=admin_id, send=False,
                )
                if new:
                    created.append(hire)
                else:
                    skipped.append((agent, artha_id, "already given in this batch"))
        send_in_background(h.pk for h in created)
    return created, skipped


def wholesale_estimate(artha_agent_ids, days, agent_count, me=None):
    """What the grant costs Padosi's Artha wallet: {per_agent:{id:price}, total, billing, balance}."""
    me = me or artha_client.me() or {}
    plans = me.get("plans") or []
    prices = {a.get("id"): a.get("monthlyPrice") for a in me.get("agents") or []}
    per_agent = {
        artha_id: _period_price(float(prices[artha_id]), days, plans) if prices.get(artha_id) else None
        for artha_id in artha_agent_ids
    }
    known = [p for p in per_agent.values() if p is not None]
    return {
        "per_agent": per_agent,
        "total": sum(known) * agent_count,
        "missing": [k for k, v in per_agent.items() if v is None],
        "billing": bool(me.get("billingEnabled", True)),
        "balance": me.get("walletBalance"),
    }


def _start(hire_id):
    # daemon=False: a request that just finished must not kill the send half-way.
    threading.Thread(
        target=_send_in_thread,
        args=(hire_id,),
        daemon=False,
        name=f"artha-hire-{hire_id}",
    ).start()


def _send_in_thread(hire_id):
    from apps.agents.models import ArthaAgentHire

    close_old_connections()
    try:
        hire = ArthaAgentHire.objects.filter(pk=hire_id).first()
        if hire:
            process_hire(hire)
    except Exception:
        logger.exception("[Artha] sending hire #%s failed", hire_id)
    finally:
        close_old_connections()


def ensure_customer(agent):
    """The Artha customer id of this insurance agent, created in Artha on first use."""
    from apps.agents.models import ArthaCustomerLink

    link = ArthaCustomerLink.objects.filter(agent=agent).first()
    if link:
        return link.artha_customer_id
    ext = external_id(agent)
    customer = artha_client.find_customer(ext)
    if not customer:
        try:
            customer = artha_client.create_customer(
                agent.fullname or f"Agent {agent.pk}", ext
            )
        except ArthaError as exc:
            # 400 "externalId already exists": another worker created it a moment ago.
            customer = artha_client.find_customer(ext) if exc.status == 400 else None
            if not customer:
                raise
    customer_id = customer.get("businessId") or customer.get("id")
    if not customer_id:
        raise ArthaError("Artha returned a customer without an id")
    link, _ = ArthaCustomerLink.objects.get_or_create(
        agent=agent, defaults={"artha_customer_id": customer_id}
    )
    return link.artha_customer_id


def _parse_dt(value):
    """Artha ISO time (UTC) -> naive local time (USE_TZ=False)."""
    if not value:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo:
        dt = dt.astimezone(ZoneInfo(settings.TIME_ZONE)).replace(tzinfo=None)
    return dt


def _remote_fields(view):
    fields = {}
    if view.get("id"):
        fields["artha_hire_id"] = view["id"]
    if view.get("status") in ("active", "expired", "stopped"):
        fields["status"] = view["status"]
    for key, attr in (("startsAt", "starts_at"), ("endsAt", "ends_at")):
        parsed = _parse_dt(view.get(key))
        if parsed:
            fields[attr] = parsed
    return fields


def _apply_view(hire, view):
    for attr, value in _remote_fields(view or {}).items():
        setattr(hire, attr, value)
    if hire.status == "pending":
        hire.status = "active"
    hire.error = ""
    hire.next_attempt_at = None
    hire.save()
    return hire


def _schedule_retry(hire, message):
    hire.error = str(message)[:1000]
    if hire.attempts >= MAX_ATTEMPTS:
        hire.status = "failed"
        hire.next_attempt_at = None
    else:
        wait = BACKOFF_MINUTES[min(hire.attempts, len(BACKOFF_MINUTES)) - 1]
        hire.next_attempt_at = datetime.datetime.now() + datetime.timedelta(
            minutes=wait
        )
    hire.save()
    return hire


def process_hire(hire):
    """Send one pending hire to Artha. Safe to call again: request_id makes Artha replay it."""
    hire.refresh_from_db()
    if hire.status != "pending":
        return hire
    if hire.artha_hire_id:
        # A renew was sent and its answer never arrived: it may have been charged already.
        hire.status = "failed"
        hire.error = (
            f"Renewal of Artha hire {hire.artha_hire_id} was not confirmed. Check its end date in Artha, "
            "then use Retry (sends again) or Renew."
        )
        hire.save()
        return hire
    hire.attempts += 1
    hire.save(update_fields=["attempts", "updated_at"])
    try:
        customer_id = ensure_customer(hire.agent)
        try:
            result = artha_client.create_hire(
                customer_id,
                hire.artha_agent_id,
                hire.days,
                hire.request_id,
                hire.limits or None,
                hire.source,
            )
            result = result or {}
            if result.get("apiKey"):
                hire.api_key_enc = seal(result["apiKey"])
            return _apply_view(hire, result.get("hire") or {})
        except ArthaError as exc:
            running_id = exc.body.get("hireId") if exc.status == 409 else None
            if not running_id:
                raise
        # Already running for this customer: extend that hire instead of paying for a second one.
        hire.artha_hire_id = running_id
        hire.save(update_fields=["artha_hire_id", "updated_at"])
        try:
            view = artha_client.renew_hire(running_id, days=hire.days)
        except ArthaError as exc:
            if exc.status is None:
                raise  # unreachable mid-renew: left marked, next run flags it for a human
            hire.artha_hire_id = (
                None  # Artha refused: nothing was renewed, safe to retry
            )
            hire.save(update_fields=["artha_hire_id", "updated_at"])
            raise
        return _apply_view(hire, view)
    except ArthaError as exc:
        logger.warning(
            "[Artha] hire %s attempt %s failed: %s", hire.request_id, hire.attempts, exc
        )
        return _schedule_retry(hire, exc)


def retry_due_hires(limit=50):
    from django.db.models import Q

    from apps.agents.models import ArthaAgentHire

    now = datetime.datetime.now()
    due = (
        ArthaAgentHire.objects.filter(status="pending")
        .filter(Q(next_attempt_at__isnull=True) | Q(next_attempt_at__lte=now))
        .order_by("created_at")[:limit]
    )
    sent = 0
    for hire in due:
        process_hire(hire)
        sent += 1
    return sent


def sync_from_artha(page_size=100):
    """Pull hires changed in Artha since the last sync and update their status/expiry here."""
    from apps.agents.models import ArthaAgentHire

    since = cache.get(SYNC_CURSOR_KEY)
    started = (
        datetime.datetime.now(datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    )
    offset = 0
    updated = 0
    while True:
        items, total = artha_client.list_hires(
            updated_since=since, limit=page_size, offset=offset
        )
        for view in items:
            fields = _remote_fields(view)
            if not fields.get("artha_hire_id"):
                continue
            fields["updated_at"] = datetime.datetime.now()
            rows = ArthaAgentHire.objects.filter(artha_hire_id=fields["artha_hire_id"])
            if view.get("requestId"):
                # A send whose answer was lost: Artha has the hire, our row is still pending.
                ArthaAgentHire.objects.filter(
                    request_id=view["requestId"],
                    status="pending",
                    artha_hire_id__isnull=True,
                ).update(error="", next_attempt_at=None, **fields)
            updated += rows.exclude(status="pending").update(**fields)
        offset += len(items)
        # total None = an Artha without paging answered everything at once.
        if total is None or not items or offset >= total:
            break
    cache.set(SYNC_CURSOR_KEY, started, timeout=None)
    return updated


def sync_job():
    if not artha_client.is_configured():
        return
    retry_due_hires()
    sync_from_artha()


# ── admin actions ──


def retry_hire(hire):
    """Send a failed hire again from scratch (admin decided, after checking Artha)."""
    hire.status = "pending"
    hire.attempts = 0
    hire.artha_hire_id = None
    hire.next_attempt_at = None
    hire.save()
    return process_hire(hire)


def renew_hire(hire):
    return _apply_view(hire, artha_client.renew_hire(hire.artha_hire_id, days=hire.days))


def stop_hire(hire):
    view = artha_client.stop_hire(hire.artha_hire_id)
    hire = _apply_view(hire, view)
    if hire.status != "stopped":
        hire.status = "stopped"
        hire.save(update_fields=["status", "updated_at"])
    return hire


# ── growth plans ──


def growth_plan_hires(subscription):
    """Pending hires for the AI agents a paid growth plan includes (one per agent, once)."""
    from apps.agents.services import growth_plans as gp

    plan = gp.PLAN_BY_SLUG.get(subscription.growth_plan or "")
    if not plan or not subscription.agent_id:
        return []
    features = gp.get_config()["plans"][plan["slug"]]["features"]
    days = 365
    if subscription.starts_at and subscription.expires_at:
        days = max(1, (subscription.expires_at - subscription.starts_at).days)
    hires = []
    for feature in gp.FEATURES:
        if feature["cat"] != "ai_team" or not features.get(feature["key"]):
            continue
        artha_id = artha_client.AGENT_MAP.get(feature.get("agent", ""))
        if not artha_id:
            continue
        value = features[feature["key"]]
        limits = (
            {LIMIT_KEYS[feature["key"]]: int(value)}
            if feature["kind"] == "number" and feature["key"] in LIMIT_KEYS
            else {}
        )
        hire, _ = request_hire(
            subscription.agent,
            artha_id,
            days,
            "growth_plan",
            f"gp-{subscription.pk}-{artha_id}",
            limits=limits,
        )
        hires.append(hire)
    return hires


# ── pricing (flag ON) ──


def catalog():
    """Retail catalog: SiteSetting override, else the prices in force in Artha (cached 5 min).

    Artha unreachable -> no prices (cached 60 s), so the tab offers "request" instead of buying.
    """
    from apps.home.models import SiteSetting

    override = SiteSetting.get_value(PRICING_SETTING_KEY, None)
    if isinstance(override, dict) and override.get("agents") and override.get("plans"):
        return override
    cached = cache.get(CATALOG_CACHE_KEY)
    if cached:
        return cached
    try:
        effective = (artha_client.public_catalog() or {}).get("effective")
    except ArthaError as exc:
        logger.warning("[Artha] public catalog unavailable: %s", exc)
        effective = None
    if not (isinstance(effective, dict) and effective.get("agents") and effective.get("plans")):
        cache.set(CATALOG_CACHE_KEY, NO_PRICES, 60)  # don't wait on a down Artha every page load
        return NO_PRICES
    cache.set(CATALOG_CACHE_KEY, effective, CATALOG_TTL)
    return effective


def _period_price(monthly, days, plans):
    reached = sorted(
        (p for p in plans if int(p.get("days") or 0) <= days),
        key=lambda p: -int(p["days"]),
    )
    discount = (reached[0].get("discountPct") or 0) / 100 if reached else 0
    return int(round(monthly * days / 30 * (1 - discount) / 10) * 10)


def price_options(artha_agent_id, cat=None):
    """[{label, days, price, gst, total}] for one agent; empty when it has no price."""
    from apps.agents.services.growth_plans import gst_total

    cat = cat or catalog()
    monthly = next(
        (a.get("monthlyPrice") for a in cat["agents"] if a.get("id") == artha_agent_id),
        None,
    )
    if not monthly:
        return []
    options = []
    for plan in cat["plans"]:
        days = int(plan.get("days") or 0)
        if days < 1:
            continue
        price = _period_price(float(monthly), days, cat["plans"])
        gst, total = gst_total(price)
        options.append(
            {
                "label": str(plan.get("label") or f"{days} days")[:50],
                "days": days,
                "price": price,
                "gst": gst,
                "total": total,
            }
        )
    return options


# ── self-hire order (flag ON) ──


class AiAgentPaymentRejected(Exception):
    """This payment must not fulfil the order; retrying cannot change that."""


def _meta_capi_purchase(order):
    """Meta Conversions API Purchase for a paid AI agent order (never raises: it runs in the payment transaction)."""
    from apps.agents.services import meta_capi

    if not meta_capi.enabled():
        return
    try:
        data = meta_capi.purchase_data(order.amount_paise / 100, f"AI agent: {order.artha_agent_id}")
        data["content_category"] = "ai_agent"
        agent = order.agent
        user = meta_capi.user_data(
            email=agent.email, phone=agent.mobile, pincode=agent.agent_pincode, external_id=agent.pk
        )
    except Exception:
        logger.exception("Meta CAPI Purchase AI_%s skipped", order.pk)
        return
    meta_capi.send("Purchase", f"AI_{order.pk}", user, data)


def fulfil_ai_agent_order(order_id, payment_id, payment=None, signature=None):
    """Mark a captured AI agent order paid and queue its hire, exactly once.

    Shared by the browser verify call, the Razorpay webhook and recover_orphaned_payments.
    Agent, plan and amount come from the AiAgentOrder row, never from the client.
    Returns (order, fulfilled). Raises AiAgentPaymentRejected.
    """
    from apps.agents.models import AiAgentOrder
    from apps.agents.services.razorpay_checkout import (
        ensure_payment_captured,
        razorpay_client,
    )
    from apps.agents.views.registration_pricing import _paise_amounts_match

    order = AiAgentOrder.objects.filter(razorpay_order_id=order_id).first()
    if not order:
        raise AiAgentPaymentRejected("Order not found.")
    if order.status == "paid":
        return order, False
    if not payment_id:
        raise AiAgentPaymentRejected("Payment details missing.")

    client = razorpay_client()
    try:
        if payment is None:
            if client is None:
                raise AiAgentPaymentRejected("Payment gateway not configured.")
            payment = client.payment.fetch(payment_id)
        payment = ensure_payment_captured(client, payment)
    except AiAgentPaymentRejected:
        raise
    except Exception as exc:
        logger.error(
            "AI agent order %s: payment %s could not be verified: %s",
            order_id,
            payment_id,
            exc,
        )
        raise AiAgentPaymentRejected("Failed to verify payment.")
    if (
        not payment
        or payment.get("id") != payment_id
        or payment.get("order_id") != order_id
    ):
        raise AiAgentPaymentRejected("Payment is not captured for this order.")
    if not _paise_amounts_match(payment.get("amount"), order.amount_paise):
        logger.error(
            "AI agent order %s amount mismatch: paid=%s expected=%s",
            order_id,
            payment.get("amount"),
            order.amount_paise,
        )
        AiAgentOrder.objects.filter(pk=order.pk).update(
            status="failed", error="Payment amount mismatch."
        )
        raise AiAgentPaymentRejected("Payment amount mismatch.")

    with transaction.atomic():
        order = AiAgentOrder.objects.select_for_update().get(pk=order.pk)
        if order.status == "paid":
            return order, False  # completed concurrently
        order.status = "paid"
        order.razorpay_payment_id = payment_id
        order.fulfilled_at = datetime.datetime.now()
        order.error = (
            "" if order.agent_id else "Agent deleted after payment: refund manually."
        )
        order.save()
        if order.agent_id:
            request_hire(
                order.agent,
                order.artha_agent_id,
                order.days,
                "purchase",
                f"order-{order.pk}",
                order=order,
            )
            _meta_capi_purchase(order)
    return order, True


# ── dashboard ──


def my_agents(agent):
    """Latest hire per Artha agent for the dashboard 'My AI agents' list."""
    from apps.agents.models import ArthaAgentHire

    latest = {}
    for hire in (
        ArthaAgentHire.objects.filter(agent=agent)
        .exclude(status="failed")
        .order_by("-created_at")[:50]
    ):
        latest.setdefault(hire.artha_agent_id, hire)
    return list(latest.values())


USAGE_LABELS = {"dailyLeads": "Leads today", "cycleLeads": "Leads this cycle", "callMinutes": "Call minutes"}


def limits_text(limits):
    """{"dailyLeads": 50} -> "50 leads a day" for lists."""
    return ", ".join(f"{value} {LIMIT_LABELS.get(key, key)}" for key, value in (limits or {}).items())


def usage_rows(usage, limits=None):
    """Artha usage {limits, caps, used, period} -> [{label, used, limit, pct, reached, resets}] for display.

    limit is what is in force: the lower of our own limit and Artha's cap (Artha stops the work there).
    """
    usage = usage if isinstance(usage, dict) else {}
    used = usage.get("used") if isinstance(usage.get("used"), dict) else {}
    caps = usage.get("caps") if isinstance(usage.get("caps"), dict) else {}
    period = usage.get("period") if isinstance(usage.get("period"), dict) else {}
    if limits is None:  # Padosi's own copy wins: admins edit it here and it is sent to Artha
        limits = usage.get("limits") if isinstance(usage.get("limits"), dict) else {}
    rows = []
    for key, value in used.items():
        value = value if isinstance(value, (int, float)) else 0
        in_force = [n for n in (limits.get(key), caps.get(key)) if isinstance(n, (int, float))]
        limit = min(in_force) if in_force else None
        rows.append({
            "label": USAGE_LABELS.get(key, key),
            "used": value,
            "limit": limit,
            "pct": None if limit is None else (100 if limit <= 0 else min(100, round(value * 100 / limit))),
            "reached": limit is not None and value >= limit,
            "resets": "at midnight" if key == "dailyLeads" else str(period.get("cycleEnd") or "")[:10],
        })
    return rows


def whatsapp_sessions(raw):
    """Artha answers the customer's WhatsApp numbers as a list (connect answers one, or null)."""
    if isinstance(raw, dict):
        raw = [raw]
    sessions = []
    for s in raw or []:
        if not isinstance(s, dict):
            continue
        qr = str(s.get("qrCode") or "")
        sessions.append({
            "id": s.get("id") or "",
            "name": s.get("name") or "",
            "status": s.get("status") or "unknown",
            "phone": s.get("phone") or "",
            # Only an image data URL may go into <img src>.
            "qr": qr if qr.startswith("data:image/") else "",
        })
    return sessions


def whatsapp_summary(sessions):
    if not sessions:
        return "not connected"
    ready = [s for s in sessions if str(s["status"]).lower() in ("ready", "connected", "working")]
    if ready:
        return f"connected{' (' + ready[0]['phone'] + ')' if ready[0]['phone'] else ''}"
    return str(sessions[0]["status"]).lower().replace("_", " ")


def live_status(agent):
    """Usage per active hire and the WhatsApp connection, from Artha (cached 5 min)."""
    from apps.agents.models import ArthaCustomerLink

    key = f"artha:agent-status:{agent.pk}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    result = {"usage": {}, "whatsapp": None}
    if artha_client.is_configured():
        for hire in my_agents(agent):
            if hire.status == "active" and hire.artha_hire_id:
                try:
                    rows = usage_rows(artha_client.hire_usage(hire.artha_hire_id), hire.limits or {})
                except ArthaError as exc:
                    logger.info("[Artha] usage of %s unavailable: %s", hire.artha_hire_id, exc)
                    continue
                result["usage"][hire.artha_agent_id] = [
                    f"{r['label']}: {r['used']}" + (f" / {r['limit']}" if r["limit"] else "") for r in rows
                ]
        link = ArthaCustomerLink.objects.filter(agent=agent).first()
        if link:
            try:
                # Never send the QR to the agent's browser: the sales team shares it on a call.
                result["whatsapp"] = {
                    "status": whatsapp_summary(whatsapp_sessions(artha_client.whatsapp_status(link.artha_customer_id)))
                }
            except ArthaError as exc:
                logger.info("[Artha] WhatsApp status unavailable: %s", exc)
    cache.set(key, result, 5 * 60)
    return result


# ── admin settings ──

WALLET_ALERT_SETTING_KEY = "ai_agents_wallet_alert"
DEFAULT_WALLET_ALERT = 5000


def wallet_alert():
    from apps.home.models import SiteSetting

    try:
        return max(0, int(SiteSetting.get_value(WALLET_ALERT_SETTING_KEY, DEFAULT_WALLET_ALERT)))
    except (TypeError, ValueError):
        return DEFAULT_WALLET_ALERT


def clean_pricing(raw):
    """Validate an admin pricing override (same shape as Artha's catalog). Raises ValueError."""
    if not isinstance(raw, dict):
        raise ValueError("Pricing must be a JSON object with 'agents' and 'plans'.")
    agents, plans = raw.get("agents"), raw.get("plans")
    if not isinstance(agents, list) or not isinstance(plans, list) or not agents or not plans:
        raise ValueError("Both 'agents' and 'plans' need at least one entry.")
    clean_agents = []
    for a in agents:
        if not isinstance(a, dict) or a.get("id") not in artha_client.ARTHA_AGENT_IDS:
            raise ValueError(f"Unknown agent id in {a!r}. Use: {', '.join(sorted(artha_client.ARTHA_AGENT_IDS))}.")
        price = a.get("monthlyPrice")
        if not isinstance(price, (int, float)) or not 0 < price <= 1000000:
            raise ValueError(f"monthlyPrice of {a['id']} must be a number from 1 to 1000000.")
        clean_agents.append({"id": a["id"], "monthlyPrice": price})
    clean_plans = []
    for p in plans:
        days, discount = (p or {}).get("days"), (p or {}).get("discountPct", 0)
        if not isinstance(days, int) or not 1 <= days <= 3650:
            raise ValueError(f"days must be a whole number from 1 to 3650 in {p!r}.")
        if not isinstance(discount, (int, float)) or not 0 <= discount <= 90:
            raise ValueError(f"discountPct must be 0 to 90 in {p!r}.")
        clean_plans.append({"label": str(p.get("label") or f"{days} days")[:50], "days": days, "discountPct": discount})
    return {"agents": clean_agents, "plans": clean_plans}
