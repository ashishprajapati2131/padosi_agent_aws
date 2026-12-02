# Scheduled jobs

**No cPanel cron is needed.** Cron did not run reliably on this host (it was
reverted in `236fd60`), so the website starts its own jobs:
`apps.agents.middleware.BackgroundJobsMiddleware` checks after each response
whether a job is due and, if so, runs it once in a background thread
(`apps/agents/services/background_jobs.py`). The claim is stored in the
shared cache (on MySQL the check-and-claim runs under `GET_LOCK`, because the
file cache's `add` is not atomic), so only one app process runs it per interval. If the thread
dies (Passenger recycle, deploy), the next request after the interval runs it
again; every job is safe to re-run.

| Every | Job | What it does |
|---|---|---|
| 1 hour | invoice retry | Razorpay-paid subscriptions from the last 2 days with no invoice (older than 15 min) get the normal invoice PDF, welcome email and sheet sync. At most 3 automatic attempts per subscription, so a broken invoice never resends the welcome email every hour. |
| 1 day | database backup | `backup_database --tag daily --retention 14`: a `mysqldump` into `backups/db_backup_daily_*.sql.gz`, keeping the newest 14 (pruning is per tag, so pre-deploy backups are kept separately). Failures are logged as `[bgjobs] daily database backup failed`. Backups stay on this host only; copying them offsite (encrypted) is not set up yet. |
| 30 min | Paldi expirations | Marks challengers WON or BLOCKED once their deadline passes (also happens when they open their dashboard). |
| 10 min | LIAFI reminders (`liafi-reminders`) | WhatsApp reminder to LIAFI registrations left part-way for the hours set in Admin → WhatsApp & OpenWA Hub (default 4): one per step, the same question or payment link again, only 9 am–9 pm, never to paid numbers; chats older than 7 days are left alone. Switch off in the Hub. |
| 10 min | Artha AI agents (`artha-ai-agents-sync`) | Sends AI agent hires still pending in Artha (retries with backoff 5 min → 1 day, gives up after 8 tries; Admin → AI Agents shows failed ones with Retry) and pulls hire status/expiry changed in Artha since the last run. Does nothing until `ARTHA_PARTNER_KEY` is set. |
| 1 day | WhatsApp log prune (`wa-log-prune`) | Deletes `WaBotMessageLog` rows older than 90 days, so the broadcast duplicate check stays fast. |
| 1 day | MDRT 2027 journey prune (`mdrt-journey-prune`) | Deletes Mission MDRT 2027 journeys (with their events and any report PDFs) that were never submitted, are still status New and were not updated for 90 days (500 per batch). |
| 1 day | API token prune (`user-token-prune`) | Deletes FastAPI `user_tokens` rows that expired, or were revoked, more than 30 days ago (1,000 rows per batch). |

Jobs need traffic: with no visitors for a while they run on the next visit.
Turn off with `BACKGROUND_JOBS_ENABLED=False` in `.env`; they are off when
`DEBUG=True` and always off in tests. Log lines start with `[bgjobs]`.

## Not scheduled (run by hand over SSH when needed)

```
cd <app root> && /home/<cpanel-user>/virtualenv/padosiagentdjango/src/3.11/bin/python manage.py <command>
```

- `expire_subscriptions [--apply]`: only matters once the expiry switch (Admin → Settings → Security) is ON; access itself is checked live at login.
- `recover_orphaned_payments --days 60 [--apply]`: lists captured registration payments that never activated an agent, and possible double charges (never auto-activated; refund those in Razorpay).
- `retry_missing_invoices --days 60 [--apply]`: same as the hourly job, for a longer window and without the 3-attempt limit.
- `backup_database --tag manual`: the deploy script already backs up before every migration (and aborts the deploy if that backup fails), and the daily job above backs up once a day.
- `repair_imported_agent_data [--apply]`: dry run by default; `--apply` writes.
- `seed_homepage --yes`: deletes and re-seeds all homepage content; refuses without `--yes` (with `DEBUG=True` on a terminal it asks instead).

## One-time after the 2026-10-01 audit deploy

1. Migration `agents.0033_index_razorpay_lookup_columns` runs automatically on
   deploy (the deploy script backs up the DB first).
2. Run `recover_orphaned_payments --days 60` (dry run). For each listed agent
   check Razorpay, then run it again with `--apply`.
3. Run `retry_missing_invoices --days 60` (dry run), then with `--apply`.

`restore_database`, `repair_imported_agent_data`, `unify_plan_display_names`,
`import_blacklisted_agents`, `seed_*`, `test_email`, `verify_production_env`
are manual-only.
