# Plan: 5 new "Digital Growth Plans" with admin on/off and per-feature toggles

Status: BUILT (phase 1). Decisions taken: buyers keep a plan switched off later until it expires; classic plans fully hidden while growth plans are on; phase 1 = web /chooseplan/ only; Limited Edition is paid via Razorpay (check the Razorpay per-payment limit before selling it).

## What you asked for
- Add 5 plans: Starter ₹4,999 · Professional ₹14,999 · Growth ₹49,999 · Legacy ₹99,999 · Limited Edition ₹4,99,999 (all + 18% GST).
- In admin, turn each plan on or off, and turn each feature in each plan on or off (or set its value).
- Buying a new plan must work exactly like buying a plan works today: Razorpay, webhook, recovery, invoice, welcome email and dashboard access, with no new bugs.
- When the new plans are turned OFF, buyers see today's 2 plans (Starter ₹1,999 / Professional ₹9,999), exactly as now.

## What the code looks like today (why this needs care)
- The plans on `/chooseplan/` are **hardcoded** in `templates/agents/plans.html`: only a Starter card and a Professional card.
- Plan slugs (`free_trial < starter < professional < exclusive`) are hardcoded in about 40 places: photo limits, the "trusted" badge, invoices, insurance offline amounts, renewal, upgrade, the mobile API and admin revenue.
  - Some checks only look for the word `"professional"` in the plan name.
- Dashboard feature gating reads SiteSetting `plan_features_config`. The admin "save features" form keeps only the 4 old slugs and drops everything else.

**So I will NOT add new values to `agent.plan_type`.** That would break those 40 places.

## Design

### 1. Each new plan rides on an existing "base tier"
| New plan | Slug | Base tier (`agent.plan_type`) | Price |
|---|---|---|---|
| Starter | `gp_starter` | `starter` | 4,999 |
| Professional | `gp_professional` | `professional` | 14,999 |
| Growth | `gp_growth` | `professional` | 49,999 |
| Legacy | `gp_legacy` | `professional` | 99,999 |
| Limited Edition | `gp_limited` | `professional` | 4,99,999 |

- A buyer's `agent.plan_type` is set to the base tier. All existing gating, photo limits, badges, invoices, renewal and the mobile app therefore keep working without changes.
- The new plan is stored on the subscription in a new field, `AgentSubscription.growth_plan` (slug). It is the record of what was bought and decides the new features.
- The `gp_` prefix keeps new slugs from being confused with the old `professional` slug.

### 2. Settings stored in one SiteSetting (same pattern as `pricing_config`)
`growth_plans_config` holds:
```json
{
  "enabled": false,
  "plans": {
    "gp_starter": {"active": true, "price": 4999, "label": "Starter", "features": {"website": true, "personal_marketing": "-", "telecaller_minutes": 0, ...}},
    ...
  }
}
```
- The defaults in code are **exactly the table in your image**, so turning it on gives the right setup straight away.
- Feature values come in 3 kinds:
  - on/off ✓/–
  - a grade (– / A / A+ / A++, for Personalized Marketing)
  - a number (Vaani minutes 3,000 / 7,500 / 15,000; Arjun daily leads 50 / 300)

### 3. Feature catalogue (21 rows from the image)
| Feature | Built today? | What "ON" does in phase 1 |
|---|---|---|
| Professional Website | yes, public profile `/profile/<slug>/` | already on for every paid agent |
| Live Digital Card | yes, `/card/<slug>/` | already on |
| Google 1st Page Rank | partly (`visibility_seo`) | turns on the `visibility_seo` + `visibility_priority_ranking` dashboard features |
| AI Visibility (ChatGPT, Gemini) | partly (`visibility_aio`, `visibility_geo`) | turns on those features |
| Reputation Management | yes (reviews, review QR) | turns on `view_reviews` and the review tools |
| Lead Manager | yes (`lead_management`, leads) | turns on the lead features |
| General / Personalized Digital Marketing | **no** | shows as included; the team delivers it as a service |
| Social Media Setup | **no** | shows as included (service) |
| Daily Business Tools, Daily Business Planner | **no** | shows "Coming soon" in the dashboard |
| Kriti, Vaani, Saarthi, Meera, Arjun | **no** (the WA bot is only for registration) | entitlement and quota are saved; dashboard shows "Coming soon" |
| Secret 1% Tools | **no** | shows as included (service) |

> Honest limit: the toggles **save** what each plan includes, and the 6 features that already exist really switch on. The AI agents (Kriti, Vaani, Saarthi, Meera, Arjun), the planner and the reminders **are not built in this project yet**. Each one is a separate project later. When one gets built, it only needs to call `growth_feature(agent, "vaani")`, which returns True, False or the quota, and the plan/admin part will already be done.

### 4. Admin page: Admin → Content → Plans & Pricing, new "Digital Growth Plans" tab
- **Master switch**: "Show new Growth Plans to buyers" ON/OFF.
- **5 plan cards**, each with:
  - a plan ON/OFF toggle
  - a price field
  - a feature list with a toggle, grade dropdown or number for each feature
- A live preview of the comparison table, the same as the image.
- Saving writes to `growth_plans_config` through `SiteSetting.set_value`, which clears the cache, and adds an audit log entry, the same as `update_plans` does today.
- It does **not** touch `plan_features_config`, so the old features form still works.

### 5. Buyer side (`/chooseplan/`)
- If `enabled` is ON and at least 1 plan is active, the page renders **only the active new plans** plus the comparison table.
- Otherwise it renders today's Starter/Professional cards **unchanged**. The old template block stays as it is, wrapped in an `{% if %}`.
- Turning 1 plan off hides only that plan. If all 5 are off, the old 2 plans come back automatically.

### 6. Checkout and activation (the part that must not break)
1. `resolve_checkout_plan_slug` also accepts a `gp_*` slug, **only if** the master switch and that plan are ON. This is checked on the server again at payment time, so a stale page cannot buy a plan that is switched off.
2. The price comes from `growth_plans_config`, never from the browser. GST uses the existing `_gst_bundle_from_base`.
3. The subscription row stores `selected_plan="<Label> Growth Plan"` and `growth_plan=gp_*`. The Razorpay notes carry the slug.
4. `_activate_paid_subscription` and `_order_plan_slug` map `gp_*` to its base tier for `agent.plan_type`.
   - The callback, webhook, recovery and admin reconcile all use this shared path, so all 4 get it.
   - Expiry is 365 days, plus the same renewal stacking as today.
5. The invoice line shows the new plan name and price. The welcome email shows the plan name.

### 7. Dashboard
- `_resolve_agent_plan` adds the ON features of the agent's growth plan on top, using the existing overlay mechanism (`filter_overlay_extras`).
- A new "My Growth Plan" card lists what the plan includes: ✓, "Coming soon" or the quota.

### 8. What happens to agents who already bought a new plan if admin turns it OFF later
**Recommended:** they keep their features until expiry. "OFF" only stops new sales. Taking away paid features would cause refund issues.

## Out of scope for phase 1 (old plans keep working there)
- Upgrade from inside the dashboard (`agent_upgrade_plan`), renewal page, insurance offline checkout, WhatsApp bot checkout, mobile app `/api/plans`.
  - They keep offering Starter/Professional only.
  - The server rejects a `gp_*` slug on those paths instead of charging a wrong amount.
- Building the AI agents, the planner, the reminders and the marketing services.

## Files touched (estimate)
- `apps/agents/models.py` + 1 migration: `AgentSubscription.growth_plan` (nullable CharField, so the migration is reversible)
- new `apps/agents/services/growth_plans.py`: defaults, config read, `growth_feature()`, slug → base tier
- `apps/agents/services/feature_unlock.py`: `resolve_checkout_plan_slug`
- `apps/agents/views/registration.py`, `registration_pricing.py`, `registration_fulfilment.py`: price, notes, activation
- `apps/agents/views/dashboard_common.py`: overlay
- `templates/agents/plans.html`: new block plus `{% if %}` around the old cards
- `apps/admin_panel/views/content.py`, `urls/content.py`, `templates/admin/content/plans.html`: admin tab
- `services/invoice.py`: plan name and amount on the invoice
- the 3 gp_ paths in the "out of scope" list: an explicit guard

## Tests
- **New** `apps/agents/test_growth_plans.py`:
  - switch OFF → the old 2 cards render and a `gp_*` checkout is rejected
  - switch ON → only active plans render
  - price and GST come from config
  - a tampered client price is ignored
  - callback, webhook and recovery set the base tier and `growth_plan`
  - a plan turned off after purchase keeps its features
  - old Starter/Professional checkout is unchanged
- **Must still pass**: `test_payment_flow`, `test_registration_e2e`, `test_feature_unlock`, `test_plan_display_sync`, `test_upgrade_pricing*`, `test_renewal_orders`, `test_orphan_paid_orders`, `test_payment_reconcile*`, `test_admin_update_plan`, `test_post_payment`, the insurance and WA bot payment tests, and `test_plans_api.py`.

## Questions for you before I build
1. **Already-bought agents when a plan is turned OFF:** keep their features until expiry? (recommended)
2. **New Professional (₹14,999) vs old Professional (₹9,999):** when the new plans are ON, are the old 2 plans fully hidden? (my plan: yes, fully hidden)
3. **Phase 1 scope:** web `/chooseplan/` only, with upgrade, renewal, insurance, WA bot and mobile staying on the old plans? Or do you want any of those in phase 1 too?
4. **Limited Edition ₹4,99,999:** is it pay online via Razorpay like the others, or "Contact us"? Razorpay may need an account limit increase for a single payment of ₹5.9 lakh including GST.

## Phase 2 (built 2026-12-02)
- Free-trial promo card also shows while growth plans are on.
- AI agents, tools and marketing services show as "Active · our team sets it up" (handled by sales).
- Dashboard upgrade: growth plans replace the classic choices; only a step up (pricier growth plan, never a lower base tier); growth holders cannot buy a classic plan.
- Renewal: a growth agent renews the same growth plan at its current admin price (even if switched off for new sales).
- Activation: days stack only for a true renewal of the same plan; activation reads the tier from `growth_plan` first.
- Insurance portal: growth plans as extra options (single + cart + online bulk), re-priced server-side at checkout.
- WhatsApp bot: sells the live growth plans (numbered menu); classic menu when off.
- Mobile API: additive `growth_plans`, `growth_plans_enabled`, `current_growth_plan` on /plans and `allowed_growth_slugs` on upgrade status; app hands off gp slugs to the web upgrade popup.
- Deploy: push to `main` → GitHub Actions → `deploy_godaddy.sh` backs up the DB and runs `migrate` automatically. Then switch growth plans ON in Admin → Growth Plans.
