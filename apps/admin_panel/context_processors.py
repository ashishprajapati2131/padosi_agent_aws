from typing import Any
from django.db import connection
from django.core.cache import cache
from apps.admin_panel.services import cloudflare
from apps.agents.services.growth_plans import FREE_AGENT_SQL


def admin_badge_counts(request):
    """
    Injects dynamic sidebar badge counts for all admin pages.

    Mirrors Laravel's layout.blade.php @php badge queries exactly.
    Queries are cached for 30 seconds to avoid running 14 COUNT queries
    on every single admin page load.

    Variables injected into every admin template context:
        pending_agents_count    – Pending Approvals  (bg-success)
        incomplete_agents_count – Registration Pending (bg-dark)
        expiring_soon_count     – Renewal Tracker    (bg-danger)
        new_leads_count         – Agent Leads        (bg-warning text-dark)
        quick_registration_leads_count – Quick Registration Leads (bg-warning text-dark)
        pending_contacts_count  – Contact Inbox      (bg-primary)
        pending_reviews_count   – Review Moderation  (bg-warning text-dark)
        unsynced_invoice_count  – Invoices           (#4f46e5)
        active_trial_count      – Free Trial Manager (bg-success)
        unclaimed_rewards_count – Referral System    (#7c3aed)
        geo_missing_count       – Geocoding Manager  (#0891b2)
        total_pincodes_count    – Pincode Manager    (#7c3aed) — always shown if >0
        notif_count             – Bell badge = sum of non-active agents + pending reviews + pending contacts
    """
    path = request.path.rstrip('/')
    if path in ['/admin', '/admin/login', '/admin/login/post', '/admin/logout', '/padosi-admin', '/padosi-admin/login', '/padosi-admin/logout']:
        return {}

    if not (request.path.startswith('/admin/') or request.path.startswith('/padosi-admin/')):
        return {}

    counts: dict[str, Any] = {
        'pending_agents_count':    0,
        'incomplete_agents_count': 0,
        'expiring_soon_count':     0,
        'new_leads_count':         0,
        'quick_registration_leads_count': 0,
        'pending_contacts_count':  0,
        'pending_reviews_count':   0,
        'unsynced_invoice_count':  0,
        'active_trial_count':      0,
        'unclaimed_rewards_count': 0,
        'geo_missing_count':       0,
        'total_pincodes_count':    0,
        'insurance_pending_count': 0,
        'payment_pending_count':   0,
        'active_feature_flags_count': 0,
        'notif_count':             0,
        'cloudflare_configured':   False,
        'cloudflare_dash_url':     '',
        # Permission-gate helpers used by the sidebar template:
        #   is_super_admin     – True for Super Admins (all items visible)
        #   admin_permissions  – set of canonical permission keys for Staff Admins
        'is_super_admin':          False,
        'admin_permissions':       set(),
        'logged_in_admin':         None,
        'nav_open':                frozenset(),
    }

    try:
        # Two SiteSetting reads per admin render; it only changes when Cloudflare settings are saved.
        counts['cloudflare_configured'] = cache.get_or_set('cloudflare_configured_v1', cloudflare.is_configured, 120)
        counts['cloudflare_dash_url'] = cloudflare.get_purge_url()
    except Exception:
        pass

    # 1. Check if aggregate badge counts are already cached
    badge_cache_key = 'admin_sidebar_counts_v4'
    cached_counts = cache.get(badge_cache_key)
    if cached_counts and isinstance(cached_counts, dict):
        counts.update(cached_counts)
    else:
        try:
            with connection.cursor() as cursor:
                # 1. Pending Approvals  ── agents.status = 'pending_approval' (excluding active unpaid event trial participants)
                now_sql = "datetime('now')" if connection.vendor == 'sqlite' else "NOW()"
                cursor.execute(f"""
                    SELECT COUNT(*) FROM agents a
                    LEFT JOIN agent_subscriptions s ON a.id = s.agent_id
                        AND s.id = (SELECT MAX(id) FROM agent_subscriptions WHERE agent_id = a.id)
                    WHERE a.status = 'pending_approval'
                      AND NOT (
                          EXISTS (
                              SELECT 1 FROM event_referral_participants erp
                              WHERE erp.agent_id = a.id
                                AND erp.grant_expires_at IS NOT NULL
                                AND erp.grant_expires_at > {now_sql}
                          )
                          AND (s.razorpay_payment_id IS NULL AND s.razorpay_order_id IS NULL)
                      )
                      AND NOT {FREE_AGENT_SQL}
                """)
                counts['pending_agents_count'] = cursor.fetchone()[0]

                # 2. Registration Pending ── agents + unmatched draft entries
                cursor.execute(
                    "SELECT COUNT(*) FROM agents WHERE status IN ('incomplete', 'pending_payment')"
                )
                agent_pending_count = cursor.fetchone()[0]
                # Also count drafts whose email isn't in agents yet
                try:
                    cursor.execute("""
                        SELECT COUNT(*) FROM agent_drafts d
                        WHERE d.registration_step >= 1
                          AND d.email NOT IN (
                              SELECT email FROM agents
                              WHERE email IS NOT NULL AND email != ''
                          )
                    """)
                    draft_pending_count = cursor.fetchone()[0]
                except Exception:
                    draft_pending_count = 0
                counts['incomplete_agents_count'] = agent_pending_count + draft_pending_count

                # 2b. Payment Initiated but Pending ── agents with razorpay order but no success callback
                try:
                    cursor.execute("""
                        SELECT COUNT(*)
                        FROM agents a
                        JOIN agent_subscriptions s ON a.id = s.agent_id
                            AND s.id = (SELECT MAX(id) FROM agent_subscriptions WHERE agent_id = a.id)
                        WHERE a.status IN ('incomplete', 'pending_payment')
                          AND s.razorpay_order_id IS NOT NULL
                          AND s.payment_status = 'pending'
                          AND s.created_at < DATE_SUB(NOW(), INTERVAL 15 MINUTE)
                    """)
                    counts['payment_pending_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['payment_pending_count'] = 0

                # 3. Renewal Tracker ── subscriptions expiring within 30 days for active agents
                try:
                    cursor.execute("""
                        SELECT COUNT(*)
                        FROM agent_subscriptions s
                        JOIN agents a ON s.agent_id = a.id
                        WHERE a.status = 'active'
                          AND s.expires_at BETWEEN NOW() AND DATE_ADD(NOW(), INTERVAL 30 DAY)
                    """)
                    counts['expiring_soon_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['expiring_soon_count'] = 0

                # 4. Agent Leads ── agent_leads.lead_status = 'new'
                try:
                    cursor.execute(
                        "SELECT COUNT(*) FROM agent_leads WHERE lead_status = 'new'"
                    )
                    counts['new_leads_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['new_leads_count'] = 0

                # 4b. Open quick-registration leads still worth a follow-up
                try:
                    cursor.execute(
                        "SELECT COUNT(*) FROM registration_leads "
                        "WHERE status NOT IN ('converted', 'abandoned')"
                    )
                    counts['quick_registration_leads_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['quick_registration_leads_count'] = 0

                # 5. Contact Inbox ── contact_submissions.status = 'pending'
                try:
                    cursor.execute(
                        "SELECT COUNT(*) FROM contact_submissions WHERE status = 'pending'"
                    )
                    counts['pending_contacts_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['pending_contacts_count'] = 0

                # 6. Review Moderation ── agent_reviews.is_approved = 0
                try:
                    cursor.execute(
                        "SELECT COUNT(*) FROM agent_reviews WHERE is_approved = 0"
                    )
                    counts['pending_reviews_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['pending_reviews_count'] = 0

                # 7. Invoices (unsynced to Google Sheet)
                try:
                    cursor.execute(
                        "SELECT COUNT(*) FROM invoices WHERE synced_to_sheet = 0"
                    )
                    counts['unsynced_invoice_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['unsynced_invoice_count'] = 0

                # 8. Free Trial Manager ── active trial agents (trial not yet expired)
                try:
                    cursor.execute(
                        "SELECT COUNT(*) FROM agents "
                        "WHERE plan_type = 'free_trial' AND trial_ends_at > NOW()"
                    )
                    counts['active_trial_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['active_trial_count'] = 0

                # 9. Referral System ── unclaimed rewards
                try:
                    cursor.execute(
                        "SELECT COUNT(*) FROM referral_codes "
                        "WHERE reward_type IS NOT NULL AND reward_claimed = 0"
                    )
                    counts['unclaimed_rewards_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['unclaimed_rewards_count'] = 0

                # 10. Geocoding Manager ── agents with pincode but no lat/lng
                try:
                    cursor.execute(
                        "SELECT COUNT(*) FROM agents "
                        "WHERE latitude IS NULL AND agent_pincode IS NOT NULL"
                    )
                    counts['geo_missing_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['geo_missing_count'] = 0

                # 11. Pincode Manager ── total pincodes (always shown if > 0)
                try:
                    cursor.execute("SELECT COUNT(*) FROM pincodes")
                    counts['total_pincodes_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['total_pincodes_count'] = 0

                # 11b. Insurance Approvals Pending
                try:
                    cursor.execute("SELECT COUNT(*) FROM agent_approval_requests WHERE status = 'pending'")
                    counts['insurance_pending_count'] = cursor.fetchone()[0]
                except Exception:
                    counts['insurance_pending_count'] = 0

                # 12. Notification Bell ── sum of:
                try:
                    cursor.execute(
                        "SELECT COUNT(*) FROM agents WHERE status != 'active'"
                    )
                    non_active_agents = cursor.fetchone()[0]
                except Exception:
                    non_active_agents = 0

                # 11c. Active Feature Flags Count
                try:
                    from apps.admin_panel.services.feature_flags import get_active_flags_count
                    counts['active_feature_flags_count'] = get_active_flags_count()
                except Exception:
                    counts['active_feature_flags_count'] = 0

                notif_count = (
                    non_active_agents
                    + counts['pending_reviews_count']
                    + counts['pending_contacts_count']
                )
                counts['notif_count'] = min(notif_count, 99)

            # Store aggregated counts in cache for 30s
            badge_keys = [
                'pending_agents_count', 'incomplete_agents_count',
                'expiring_soon_count', 'new_leads_count',
                'quick_registration_leads_count',
                'pending_contacts_count', 'pending_reviews_count',
                'unsynced_invoice_count', 'active_trial_count',
                'unclaimed_rewards_count', 'geo_missing_count',
                'total_pincodes_count', 'insurance_pending_count',
                'payment_pending_count', 'active_feature_flags_count', 'notif_count'
            ]
            cache.set(badge_cache_key, {k: counts[k] for k in badge_keys}, timeout=120)  # 16 COUNTs; was 30s
        except Exception:
            pass

    # 13. Fetch logged in admin details + inject permission-gate context
    try:
        from apps.admin_panel.models.admin_auth import Admin
        token = request.COOKIES.get("session_token")
        live_admin = getattr(request, "admin_user", None)
        if live_admin is not None:
            # Set by AdminPermissionMiddleware from a fresh Admin row on every request: permission
            # changes show at once (the 30 s cache below kept revoked items in the sidebar).
            is_super = live_admin.role == "super"
            counts['logged_in_admin'] = live_admin
            counts['is_super_admin'] = is_super
            counts['admin_permissions'] = (
                set(live_admin.permissions) if (not is_super and isinstance(live_admin.permissions, list)) else set()
            )
            # Sidebar links follow registry.ROUTE_PERMISSIONS, the same map the RBAC middleware enforces.
            from apps.admin_panel.registry import open_route_names
            counts['nav_open'] = open_route_names(counts['admin_permissions'], is_super)
        elif token:
            admin_cache_key = f'admin_session_{token}'
            cached_admin_info = cache.get(admin_cache_key)
            if cached_admin_info and isinstance(cached_admin_info, dict):
                counts['logged_in_admin'] = cached_admin_info.get('admin_obj')
                counts['is_super_admin'] = cached_admin_info.get('is_super', False)
                counts['admin_permissions'] = cached_admin_info.get('permissions', set())
            else:
                with connection.cursor() as cursor:
                    from apps.admin_panel.auth import session_token_candidates
                    cursor.execute("SELECT id FROM user_sessions WHERE session_token IN (%s, %s) AND expires_at > NOW() LIMIT 1", session_token_candidates(token))
                    row = cursor.fetchone()
                    if row:
                        session_id = row[0]
                        cursor.execute("SELECT data_value FROM user_session_data WHERE session_id = %s AND data_key = 'admin_id' LIMIT 1", [session_id])
                        d_row = cursor.fetchone()
                        if d_row:
                            admin_id = int(d_row[0])
                            admin_obj = Admin.objects.filter(id=admin_id).first()
                            counts['logged_in_admin'] = admin_obj
                            if admin_obj:
                                is_super = (admin_obj.role == 'super')
                                counts['is_super_admin'] = is_super
                                perms = set(admin_obj.permissions) if (not is_super and isinstance(admin_obj.permissions, list)) else set()
                                counts['admin_permissions'] = perms
                                cache.set(admin_cache_key, {
                                    'admin_obj': admin_obj,
                                    'is_super': is_super,
                                    'permissions': perms
                                }, timeout=30)
    except Exception:
        pass

    if not counts['nav_open'] and (counts['is_super_admin'] or counts['admin_permissions']):
        from apps.admin_panel.registry import open_route_names
        counts['nav_open'] = open_route_names(counts['admin_permissions'], counts['is_super_admin'])
    return counts
