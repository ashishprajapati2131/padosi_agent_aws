"""Scheduled jobs without cron, for shared hosting.

cPanel cron did not run reliably on this host (and was reverted in
236fd60), and a forever-looping thread dies whenever Passenger recycles or
idles the app process. So jobs are triggered by traffic instead:
BackgroundJobsMiddleware calls maybe_run_due_jobs() after each response. A
job whose interval has passed is claimed with cache.add (Redis or the file
cache, shared by every app process; on MySQL the claim is serialized with
GET_LOCK, see _claim) and runs once in a daemon thread. If the
thread dies, the claim simply expires and the next request after the
interval runs it again; every job is safe to re-run.

On only when settings.BACKGROUND_JOBS_ENABLED (default: on when DEBUG is
off) and never during tests. Audit 2026-10-01 F-21 / F-39.
"""

import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from io import StringIO

from django.conf import settings
from django.core.cache import cache
from django.db import close_old_connections

logger = logging.getLogger(__name__)

# Automatic retries per subscription, so a permanently failing invoice does
# not resend the welcome email every hour.
AUTO_MAX_ATTEMPTS = 3


@contextmanager
def _mysql_named_lock(name):
    """Yield True when this process holds MySQL GET_LOCK(name); always True elsewhere.

    Same approach as the step-1 draft lock in apps/agents/views/registration.py.
    """
    from django.db import connection

    if connection.vendor != "mysql":
        yield True
        return
    lock_name = f"padosi:{name}"[:64]  # MySQL lock names are capped at 64 chars
    has_lock = False
    try:
        with connection.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s, 0)", [lock_name])
            res = cur.fetchone()
            has_lock = bool(res and res[0] == 1)
    except Exception:
        has_lock = False
    try:
        yield has_lock
    finally:
        if has_lock:
            try:
                with connection.cursor() as cur:
                    cur.execute("SELECT RELEASE_LOCK(%s)", [lock_name])
            except Exception:
                pass


def _claim(key, value, timeout):
    """cache.add made atomic across processes.

    FileBasedCache.add is get-then-set, so two processes could both claim the
    same key; on MySQL the check+set runs under a named lock instead.
    """
    with _mysql_named_lock(key) as has_lock:
        return bool(has_lock and cache.add(key, value, timeout=timeout))


def jobs_enabled():
    if getattr(settings, "TESTING", False):
        return False
    # Default mirrors settings.py: on in production (DEBUG=False), off in dev.
    default = not settings.DEBUG
    return bool(getattr(settings, "BACKGROUND_JOBS_ENABLED", default))


# SiteSetting: payment ids whose invoice an admin deleted (Admin → Invoices → 🗑).
DELETED_INVOICE_PAYMENTS = "invoice_deleted_payment_ids"


def deleted_invoice_payments():
    from apps.home.models.site_setting import SiteSetting

    value = SiteSetting.get_value(DELETED_INVOICE_PAYMENTS, [])
    return [str(v) for v in value] if isinstance(value, list) else []


def retry_missing_invoices(
    days=7, min_age_minutes=15, apply=False, max_attempts=None, write=None
):
    """Find (and with apply=True, fulfil) Razorpay-paid subscriptions that
    have no invoice. Returns the number found."""
    from apps.agents.models import AgentSubscription, Invoice
    from apps.agents.services.account_auth import is_real_razorpay_id
    from apps.agents.services.post_payment import fulfill_invoice_and_welcome
    from apps.agents.services.test_markers import TEST_EMAIL_DOMAIN, TEST_PAYMENT_PREFIX

    write = write or (lambda line: None)
    now = datetime.now()
    subs = (
        AgentSubscription.objects.filter(
            payment_status="completed",
            starts_at__gte=now - timedelta(days=days),
            starts_at__lte=now - timedelta(minutes=min_age_minutes),
        )
        .exclude(razorpay_payment_id__isnull=True)
        .exclude(razorpay_payment_id="")
        .exclude(razorpay_payment_id__startswith=TEST_PAYMENT_PREFIX)
        .exclude(razorpay_payment_id__in=deleted_invoice_payments())  # deleted on purpose by an admin
        .exclude(agent__email__iendswith="@" + TEST_EMAIL_DOMAIN)
        .select_related("agent")
        .order_by("starts_at")
    )

    missing = 0
    for sub in subs:
        if not is_real_razorpay_id(sub.razorpay_payment_id, "pay_") or not sub.agent:
            continue
        if Invoice.objects.filter(razorpay_payment_id=sub.razorpay_payment_id).exists():
            continue
        missing += 1
        write(
            f"MISSING_INVOICE  sub #{sub.pk}  {sub.razorpay_payment_id}  "
            f"agent #{sub.agent_id} {sub.agent.email}  {sub.selected_plan}  Rs {sub.registration_amount}"
        )
        if not apply:
            continue
        if max_attempts:
            attempts_key = f"bgjobs:invoice-attempts:{sub.pk}"
            attempts = cache.get(attempts_key) or 0
            if attempts >= max_attempts:
                write(
                    f"    skipped: {attempts} automatic attempts already failed; run the command by hand"
                )
                continue
            cache.set(attempts_key, attempts + 1, timeout=7 * 86400)
        # One fulfilment per subscription at a time (command vs. web job).
        lock_key = f"bgjobs:invoice-lock:{sub.pk}"
        if not _claim(lock_key, 1, timeout=30 * 60):
            write("    skipped: another retry is running for it")
            continue
        try:
            if Invoice.objects.filter(
                razorpay_payment_id=sub.razorpay_payment_id
            ).exists():
                continue
            invoice = fulfill_invoice_and_welcome(sub.agent, sub)
            write(f"    invoice={getattr(invoice, 'invoice_number', None)}")
        except Exception as err:
            logger.exception("Invoice retry failed for subscription %s", sub.pk)
            write(f"    failed: {err}")
        finally:
            cache.delete(lock_key)
    return missing


def _invoice_job():
    found = retry_missing_invoices(
        days=2,
        apply=True,
        max_attempts=AUTO_MAX_ATTEMPTS,
        write=lambda line: logger.info("[bgjobs] %s", line),
    )
    if found:
        logger.warning(
            "[bgjobs] retried fulfilment for %s paid subscription(s) without an invoice",
            found,
        )


def _paldi_expiry_job():
    from django.core.management import call_command

    out = StringIO()
    call_command("process_event_referral_expirations", stdout=out)


def _system_load_monitor_job():
    try:
        from apps.admin_panel.services.system_monitor import SystemMonitorService

        SystemMonitorService.check_and_alert(threshold=95.0)
    except Exception as e:
        logger.warning(f"[bgjobs] system-load-monitor check failed: {e}")


WA_LOG_RETENTION_DAYS = 90


def _wa_log_prune_job():
    """Keep the WhatsApp message log bounded: drop rows older than WA_LOG_RETENTION_DAYS in small batches."""
    from apps.wa_agent_bot.models import WaBotMessageLog

    cutoff = datetime.now() - timedelta(days=WA_LOG_RETENTION_DAYS)
    deleted = 0
    while True:
        ids = list(
            WaBotMessageLog.objects.filter(created_at__lt=cutoff).values_list(
                "id", flat=True
            )[:1000]
        )
        if not ids:
            break
        deleted += WaBotMessageLog.objects.filter(id__in=ids).delete()[0]
    if deleted:
        logger.info(
            "[bgjobs] pruned %s WhatsApp message log row(s) older than %s days",
            deleted,
            WA_LOG_RETENTION_DAYS,
        )


def _user_token_prune_job():
    """Drop FastAPI JWT registry rows (user_tokens) expired or revoked over 30 days ago."""
    from django.db import connection

    cutoff = datetime.now() - timedelta(days=30)
    deleted = 0
    with connection.cursor() as cursor:
        while True:
            cursor.execute(
                "DELETE FROM user_tokens WHERE expires_at < %s"
                " OR (is_revoked = 1 AND created_at < %s) LIMIT 1000",
                [cutoff, cutoff],
            )
            deleted += cursor.rowcount
            if cursor.rowcount < 1000:
                break
    if deleted:
        logger.info("[bgjobs] pruned %s old user_tokens row(s)", deleted)


DAILY_BACKUP_RETENTION = 14


def _daily_backup_job():
    """Daily mysqldump into backups/ (db_backup_daily_*), keeping the newest 14."""
    from django.core.management import call_command

    # shortcut: backups stay on this host only (unencrypted, same account as the
    # site); copy them offsite, encrypted, once the owner picks a destination.
    try:
        call_command(
            "backup_database",
            tag="daily",
            retention=DAILY_BACKUP_RETENTION,
            stdout=StringIO(),
        )
    except Exception:
        logger.exception("[bgjobs] daily database backup failed")


def _account_deletion_purge_job():
    """After ~30 days locked: full backup then purge private live fields."""
    from apps.admin_panel.services.account_deletion_service import (
        purge_due_deletion_requests,
    )

    try:
        stats = purge_due_deletion_requests()
        if stats.get("scanned"):
            logger.info("[bgjobs] account-deletion-purge %s", stats)
    except Exception:
        logger.exception("[bgjobs] account-deletion-purge failed")


def _wa_broadcast_job():
    """Send due WhatsApp broadcast messages; runs ~50 s so it never overlaps the next 60 s claim."""
    from apps.wa_agent_bot.services.broadcast import process_broadcasts

    process_broadcasts()


def _openwa_keepalive_job():
    """The OpenWA server is on Render's free plan, which sleeps after ~15 min without requests
    (and drops the WhatsApp session); a status request every 5 min keeps it awake."""
    from apps.wa_agent_bot.services.openwa_admin_service import get_openwa_session_status

    status = get_openwa_session_status()
    if not status.get("online") and status.get("status") != "not_configured":
        logger.warning("[bgjobs] OpenWA keep-alive: server not reachable (%s)", status.get("error"))


def _liafi_reminder_job():
    """WhatsApp reminders for LIAFI registrations left part-way (Admin → WhatsApp Hub sets the hours)."""
    from apps.wa_agent_bot.services.liafi_flow import send_due_reminders

    send_due_reminders()


def _mdrt_journey_prune_job():
    """Mission MDRT 2027 visits never submitted and untouched for 90 days (the public page creates them freely)."""
    from apps.wa_agent_bot.services.mdrt2027 import prune_abandoned

    deleted = prune_abandoned()
    if deleted:
        logger.info("[bgjobs] pruned %s abandoned MDRT 2027 journey(s)", deleted)


def _artha_ai_agents_job():
    """Retry AI agent hires still pending in Artha (backoff) and pull status/expiry changes."""
    from apps.agents.services.ai_agents import sync_job

    sync_job()


# (name, interval in seconds, function)
JOBS = (
    ("artha-ai-agents-sync", 10 * 60, _artha_ai_agents_job),
    ("openwa-keepalive", 5 * 60, _openwa_keepalive_job),
    ("wa-broadcast", 60, _wa_broadcast_job),
    ("liafi-reminders", 10 * 60, _liafi_reminder_job),
    ("system-load-monitor", 60, _system_load_monitor_job),
    ("invoice-retry", 60 * 60, _invoice_job),
    ("paldi-expirations", 30 * 60, _paldi_expiry_job),
    ("wa-log-prune", 24 * 60 * 60, _wa_log_prune_job),
    ("mdrt-journey-prune", 24 * 60 * 60, _mdrt_journey_prune_job),
    ("user-token-prune", 24 * 60 * 60, _user_token_prune_job),
    ("daily-db-backup", 24 * 60 * 60, _daily_backup_job),
    ("account-deletion-purge", 24 * 60 * 60, _account_deletion_purge_job),
)


def _run(name, func):
    close_old_connections()
    try:
        func()
    except Exception:
        logger.exception("[bgjobs] job %s failed", name)
    finally:
        close_old_connections()


def maybe_run_due_jobs():
    """Start each job whose interval has passed, at most once across processes."""
    if not jobs_enabled():
        return []
    started = []
    for name, interval, func in JOBS:
        key = f"bgjobs:last-run:{name}"
        try:
            # cache.get first: the cheap common case needs no DB round trip.
            if cache.get(key) or not _claim(
                key, datetime.now().isoformat(), timeout=interval
            ):
                continue
        except Exception:
            continue
        threading.Thread(
            target=_run, args=(name, func), daemon=True, name=f"bgjob-{name}"
        ).start()
        started.append(name)
    return started
