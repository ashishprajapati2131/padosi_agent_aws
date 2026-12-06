"""
Post-payment fulfillment that must not block Razorpay verify/activate.

Invoice PDF, welcome email, and Google Sheet sync can take tens of seconds.
The checkout JSON response has to return as soon as the subscription is marked
paid, otherwise the success message never reaches the browser.
"""

import logging
import os
import threading

from django.conf import settings
from django.db import close_old_connections, transaction

logger = logging.getLogger(__name__)


def queue_invoice_and_welcome(agent_id, subscription_id):
    """Run invoice + welcome email after the current DB transaction commits."""
    if not agent_id or not subscription_id:
        logger.error(
            "queue_invoice_and_welcome skipped: agent_id=%s subscription_id=%s",
            agent_id,
            subscription_id,
        )
        return

    agent_id = int(agent_id)
    subscription_id = int(subscription_id)

    def _start():
        thread = threading.Thread(
            target=_run_invoice_and_welcome,
            args=(agent_id, subscription_id),
            daemon=False,
            name=f"invoice-welcome-{agent_id}",
        )
        thread.start()

    try:
        if transaction.get_connection().in_atomic_block:
            transaction.on_commit(_start)
            return
    except Exception:
        logger.exception(
            "Could not attach invoice/welcome to on_commit for agent %s",
            agent_id,
        )
    _start()


def fulfill_invoice_and_welcome(agent, subscription):
    """Synchronous fulfillment used by the background worker (and tests)."""
    from apps.agents.services.brevo import email_service
    from apps.agents.services.invoice import invoice_service
    from apps.agents.services.test_markers import is_test_subscription

    if is_test_subscription(subscription):
        return None

    invoice = None
    pdf_path = None
    try:
        invoice = invoice_service.generate_from_subscription(
            agent,
            subscription,
            sync_sheet=False,
        )
        if invoice and invoice.pdf_path:
            pdf_path = os.path.join(
                settings.MEDIA_ROOT, "app", "private", invoice.pdf_path
            )
    except Exception:
        logger.exception(
            "Invoice generation failed for subscription %s",
            getattr(subscription, "id", None),
        )

    try:
        from apps.agents.services.account_auth import (
            default_agent_temp_password,
            verify_agent_password,
        )

        temp_password = default_agent_temp_password(agent)
        # Agents who chose their own password (app signup, a change) must not be told
        # their mobile number is the password.
        if not verify_agent_password(agent.email, temp_password, agent)[0]:
            temp_password = ""
        sent = email_service.send_welcome(
            to_email=agent.email,
            to_name=agent.fullname,
            temp_password=temp_password,
            plan_name=subscription.selected_plan,
            attachment_path=pdf_path,
        )
        if sent is False:
            # shortcut: nothing durable records a sent welcome, so the hourly retry
            # (invoice-based) cannot resend it; needs a model field + migration to fix.
            logger.error(
                "Welcome email not delivered for agent %s (subscription %s)",
                getattr(agent, "id", None),
                getattr(subscription, "id", None),
            )
    except Exception:
        logger.exception(
            "Welcome email failed for agent %s", getattr(agent, "id", None)
        )

    if invoice and pdf_path:
        send_invoice_on_whatsapp(agent, invoice, pdf_path)

    if invoice:
        try:
            invoice_service.sync_to_google_sheet(invoice)
        except Exception:
            logger.exception(
                "Google Sheet sync failed for invoice %s",
                getattr(invoice, "invoice_number", None),
            )
    return invoice


def send_invoice_on_whatsapp(agent, invoice, pdf_path):
    """The invoice PDF on WhatsApp, for agents who registered with the WhatsApp bot (they are in a
    chat with it, so the message can go out). Website signups get it by email only. Never raises."""
    try:
        from apps.wa_agent_bot.models import WaBotSession
        from apps.wa_agent_bot.services.message_sender import send_document_message

        session = WaBotSession.objects.filter(agent=agent).order_by("-last_message_at").first()
        if not session or not os.path.exists(pdf_path):
            return None
        number = str(invoice.invoice_number or invoice.pk)
        safe_number = "".join(c if c.isalnum() or c in "-_" else "-" for c in number)
        result = send_document_message(
            session.phone_number,
            pdf_path,
            f"PadosiAgent-Invoice-{safe_number}.pdf",
            caption=f"\U0001f9fe Your PadosiAgent invoice {number}",
            category="welcome",
            session=session,
        )
        if not result.get("success"):
            logger.warning("Invoice %s not sent on WhatsApp: %s", number, result.get("error"))
        return result
    except Exception:
        logger.exception("Invoice WhatsApp send failed for agent %s", getattr(agent, "id", None))
        return None


def _run_invoice_and_welcome(agent_id, subscription_id):
    close_old_connections()
    try:
        from apps.agents.models import Agent, AgentSubscription

        agent = Agent.objects.filter(pk=agent_id).first()
        subscription = AgentSubscription.objects.filter(pk=subscription_id).first()
        if not agent or not subscription:
            logger.error(
                "Invoice/welcome skipped: agent=%s subscription=%s missing",
                agent_id,
                subscription_id,
            )
            return
        fulfill_invoice_and_welcome(agent, subscription)
    except Exception:
        logger.exception("Background invoice/welcome failed for agent %s", agent_id)
    finally:
        close_old_connections()
