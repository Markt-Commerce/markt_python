# Server-Driven Re-engagement Notifications — Spec

Status: **Implemented (behind `REENGAGEMENT_ENABLED`, default off)** — branch `feat/reengagement-notifications`.
Scope: `markt_python` (backend). Depends on mobile push (FCM/APNs) being live.
Related: `app/notifications/reengagement.py`, `app/notifications/services.py`,
`main/schedules.py`.

### Implementation status (as built)

- **Engine:** `app/notifications/reengagement.py` — kill switch, shared guard
  (quiet hours, frequency cap, cooldown, eligibility/preference), 14 campaign
  tasks. Registered in Celery autodiscover + beat (`main/schedules.py`).
- **Foundation:** `users.last_active_at` (migration `d7e3b1a9c025`) + throttled
  `touch_last_active` on `/users/bootstrap` and socket connect.
- **First wave (built):** inactivity, abandoned cart, streak-at-risk,
  saved-item sale, fulfilment reminder, seller weekly digest.
- **Second wave (built):** saved-item low stock, request expiring soon,
  request offers waiting, followed-seller new listing, listing out of stock,
  seller inactivity win-back, tier almost-there, weekly leaderboard reset.
- **Mobile:** deep-link cases added; the old on-device reminder worker
  (`services/backgroundTasks.ts`, `expo-background-task`) has been **removed** —
  it's redundant now that re-engagement is server push (§11).
- **Not yet built:** badge-almost-earned, seller reliability-drop,
  draft-listing reminder; per-user timezone (single-market WAT stopgap); email
  channel for inactivity tiers; the abandoned-cart second (24h) nudge.

---

## 1. Why this exists

Markt's growth depends on bringing users *back* into the app. Today every
notification the backend sends is **transactional** — it reacts to something
that happened *to* the user (an order moved, an offer arrived, a payment
cleared). There is **no proactive, lifecycle-driven outreach** to quiet users.

The only re-engagement that exists is an **on-device** worker in the mobile app
(`services/backgroundTasks.ts`: 48h "we miss you", abandoned cart, daily
streak). That approach is structurally unreliable for its own purpose:

- It fires only when `expo-background-task` (Android WorkManager / iOS
  BGTaskScheduler) grants a background slot. The OS **deprioritizes apps the
  user hasn't opened recently** and gives a force-quit iOS app **no** slot at
  all — i.e. it withholds execution from exactly the inactive users the
  re-engagement reminder targets.
- In practice the worker only runs near active use, when `sinceOpen >= 48h`
  and the streak check are both false, so only the abandoned-cart branch ever
  fires — and only as an in-app banner while the app is open.

**Decision:** re-engagement must be driven from the **server** as real push
notifications. A closed or force-quit app still receives FCM/APNs pushes, so
the server path reaches the users on-device logic cannot. On-device reminders
are kept only as an optional supplement (see §11).

### Prerequisite (hard dependency)

Server push must actually be delivering end-to-end before this ships:

1. **Mobile build config** — `android.googleServicesFile` + the
   `expo-notifications` plugin in `app.json` (done on branch
   `feat/payment-at-handover` side-work; needs a new EAS build).
2. **EAS credentials** — Android FCM v1 service account key and iOS APNs key
   uploaded to EAS.
3. **Verification** — the `push_tokens` table receives rows from real devices,
   and a manually triggered `PushService.send_to_user` lands on a backgrounded
   device.

If push is not verified, this layer does nothing observable. Do not ship it
blind.

---

## 2. Goals / non-goals

**Goals**

- A small set of **scheduled campaigns** that detect lifecycle states
  (inactivity, abandoned cart) and send a push (+ optional email).
- Reuse the existing notification pipeline: `NotificationService`,
  `PushService`, `CHANNEL_CONFIG`, preference gating, Expo delivery, deep-link
  routing — do **not** build a parallel sender.
- Respect user preferences, a global **frequency cap**, **quiet hours**, and
  **idempotency** (never send the same campaign twice for the same trigger).
- Be measurable (sent / opened / returned).

**Non-goals (this phase)**

- No marketing campaign console / admin-authored broadcasts (separate effort;
  `PROMOTIONAL` already exists for that and can be scheduled later on the same
  rails).
- No ML/propensity targeting. Rules only.
- No SMS re-engagement (push + email only).
- No rider (`DEL_`) re-engagement — riders are operational, not a retention
  surface.

---

## 3. Architecture overview

```
Celery beat (main/schedules.py)
   │  every N minutes/hours
   ▼
app/notifications/reengagement.py        ← new module
   ├─ select_inactive_users(tier)        ← candidate query, batched
   ├─ select_abandoned_carts()
   └─ for each candidate:
         guard: eligibility + frequency cap + quiet hours + idempotency
         → NotificationService.create_notification(user_id, <TYPE>, metadata_=…)
              → existing fan-out: WebSocket (if online) / PUSH / EMAIL
              → PushService.send_to_user → Expo → FCM/APNs
```

Everything downstream of `create_notification` already exists and is battle-
tested. The new code is **candidate selection + guards**, not delivery.

Each campaign task:
- runs read-mostly, selects candidates in **bounded batches** (e.g. 500) so one
  tick can't stall a worker,
- records a send so the next tick skips already-contacted users (§8),
- swallows per-candidate errors and continues (same posture as the existing
  tasks in `app/notifications/tasks.py`).

---

## 4. New notification types

Add to `NotificationType` (`app/notifications/models.py`). Separate types (not
reusing `PROMOTIONAL`) so each gets its own template, channel policy, deep link,
and preference gate:

| Type | Purpose |
|------|---------|
| `REENGAGEMENT_INACTIVITY` | "We miss you" — user inactive ≥ tier threshold |
| `ABANDONED_CART` | Items left in cart, not checked out |

> Optional later, same rails: `BACK_IN_STOCK`, `PRICE_DROP`,
> `FOLLOWED_SELLER_POSTED`, `SAVED_REQUEST_HAS_OFFERS`. Out of scope now.

### Templates (`NotificationService.TEMPLATES`)

```python
NotificationType.REENGAGEMENT_INACTIVITY: {
    "title": "{title}",      # emitter picks per tier (see §6.1)
    "message": "{message}",
},
NotificationType.ABANDONED_CART: {
    "title": "Your cart is waiting",
    "message": "{message}",  # e.g. "You left 2 items in your cart."
},
```

### Channel config (`NotificationService.CHANNEL_CONFIG`)

```python
NotificationType.REENGAGEMENT_INACTIVITY: {
    "channels": [DeliveryChannel.PUSH],   # user is inactive → no live WS; email handled by tier (§6.1)
    "immediate_websocket": False,
    "always_push": True,                  # the whole point is to reach a closed app
},
NotificationType.ABANDONED_CART: {
    "channels": [DeliveryChannel.PUSH, DeliveryChannel.EMAIL],
    "immediate_websocket": False,
    "always_push": True,
    "always_email": False,                # push first; email only on the later nudge (§6.2)
},
```

Note the current `always_push`/`push_when_offline` logic in
`create_notification`: with `immediate_websocket: False` the WebSocket is never
attempted, so `always_push: True` is required or push is skipped. (Leaving a
type out of `CHANNEL_CONFIG` entirely defaults it to WebSocket-only — the exact
trap documented at `ITEM_UNFULFILLED` — so both new types **must** have an
entry.)

### Preference gating

`send_push_notification` already honors `user.settings.push_notifications`, and
`send_email_notification` honors `email_notifications` / `marketing_notifications`.

Re-engagement is **marketing-class** outreach. Decision to confirm (§13):

- Gate **both** new types behind `marketing_notifications` (the "Deals and
  Recommendations" toggle in the mobile settings screen), *in addition to* the
  push/email channel toggles. Abandoned-cart is arguably transactional, but
  treating it as marketing is the privacy-safe default and matches the mobile
  copy. This needs a small explicit check in the campaign guard, since neither
  new type is in `TRANSACTIONAL_EMAIL_TYPES` and the marketing gate in
  `send_email_notification` only applies to `PROMOTIONAL` today.

---

## 5. Data model changes (migrations)

### 5.1 `users.last_active_at` — the missing signal (blocker)

There is **no reliable last-activity timestamp today.** `User.last_login_at`
only moves on login, and once "stay logged in" lands (long-lived sessions)
logins become rare — so `last_login_at` would wildly over-count "inactive"
users. The Redis `online_users` set is point-in-time only (no history).

Add:

```python
# app/users/models.py — User
last_active_at = db.Column(db.DateTime, index=True)
```

Update it on **meaningful activity**, cheaply and throttled (write at most once
per ~15 min per user to avoid a write on every request):

- Best single hook: `GET /users/bootstrap` (called on every app foreground) and
  socket connect (`main/sockets.py` `online_users` sadd path).
- Throttle via a Redis key `last_active_touch:{user_id}` with a 15-min TTL;
  only write the column when the key is absent.

This column is the backbone of inactivity targeting; without it the inactivity
campaign cannot be trusted. **This is the first thing to build.**

### 5.2 Idempotency / send log

Two options — **prefer A**:

**A. Reuse the `notifications` table (no new table).** A row is already written
for every `create_notification`. The guard queries:
"has a `REENGAGEMENT_INACTIVITY` notification for this user been created within
the campaign's cooldown?" via the existing
`idx_notification_user_type` index. Zero schema cost, and the user also sees the
nudge in their in-app Alerts list, which is desirable.

**B. Dedicated `reengagement_sends` table** if we later need per-campaign
analytics the notifications table can't express. Defer until A proves
insufficient.

No frequency state beyond the notifications table is needed for v1 (§7 derives
the global cap from it too).

---

## 6. Campaign logic

### 6.1 Inactivity win-back (`REENGAGEMENT_INACTIVITY`)

Tiered, so a user gets at most a few touches as they go cold, not a daily nag:

| Tier | Inactive for | Channels | Copy (title / message) |
|------|--------------|----------|------------------------|
| T1 | 3 days | push | "We miss you at Markt 👀" / "See what's new in your feed and niches." |
| T2 | 7 days | push + email | "Still thinking it over?" / "New sellers and products near you this week." |
| T3 | 30 days | push + email | "Come back for 10% off" / (promo optional, coordinate with monetization) |

Selection (per tier, pseudo-SQL):

```
users where
    last_active_at BETWEEN (now - tier.max) AND (now - tier.min)   # the band for this tier
    and settings.push_notifications = true
    and settings.marketing_notifications = true
    and email_verified = true
    and not is_banned / is_deleted
    and no REENGAGEMENT_INACTIVITY notification created in the last `tier.cooldown`
```

Banding (`BETWEEN min AND max`) rather than `< threshold` is what prevents a
user matching all three tiers on the same night: the 3-day band ends where the
7-day band begins. Run **once daily** (e.g. 10:00 in the user's region — see
§9 send-time) so the task samples each band once.

`metadata_` carries `{"title": ..., "message": ..., "tier": "T1"}`; deep link
is the home/feed — add a case to the mobile `resolveNotificationRoute` for
`type === "reengagement_inactivity"` → `/(tabs)` (or null → Alerts list).

### 6.2 Abandoned cart (`ABANDONED_CART`)

A cart is "abandoned" when it has items, the latest item activity is older than
the window, and it has not converted to an order.

- Cart activity signal: `max(CartItem.created_at)` (or `updated_at`) for the
  cart — **not** `Cart.updated_at`, which only moves when the `carts` row itself
  changes, not when a child `cart_item` is added. Items are the signal.
- Not converted: no `Order` for this buyer created after that cart activity.
  (Confirm the exact cart→order lifecycle with `app/cart` + `app/orders`; if a
  cart is deleted/cleared on checkout, "cart still has items" alone suffices.)
- Respect `Cart.expires_at`: don't nudge a cart that's already expired/cleared.

Two touches max per abandoned cart:

| Nudge | After | Channels |
|-------|-------|----------|
| N1 | 1 hour of inactivity | push |
| N2 | 24 hours | push + email |

Guard: skip if an `ABANDONED_CART` notification exists for this user since the
cart's last activity (so re-adding items re-arms it, but a static cart isn't
nudged more than N1/N2).

Run **every 15–30 min** (so the 1-hour N1 is reasonably prompt).

`reference_type="cart"`, `reference_id=<cart id>`, deep link → `/cart`
(add the `cart` case to `resolveNotificationRoute`).

---

## 7. Frequency cap & quiet hours (cross-campaign)

A central guard in `reengagement.py`, applied to every candidate before send:

- **Global cap:** at most **1 re-engagement push per user per 24h**, and **≤ 3
  per 7 days**, across all campaigns combined. Derived by counting
  re-engagement-class notifications in the `notifications` table within the
  window (§5.2A). Transactional notifications don't count against this cap.
- **Quiet hours:** never send between **21:00 and 08:00 in the user's local
  time**. Requires a user timezone (see §9). Until timezone exists, use a
  single app-default timezone (Africa/Lagos) as a stopgap and document it.
- **Priority when capped:** abandoned-cart outranks inactivity (closer to
  revenue). If both would fire in a tick, send cart, defer inactivity.

Implement as one function:

```python
def may_send(session, user_id, campaign) -> bool:
    if _in_quiet_hours(user_id): return False
    if _reengagement_count(session, user_id, hours=24) >= 1: return False
    if _reengagement_count(session, user_id, hours=24*7) >= 3: return False
    if _campaign_cooldown_active(session, user_id, campaign): return False
    return True
```

---

## 8. Idempotency & safety

- **Per-campaign cooldown** (§5.2A) is the primary dedup: query the
  notifications table before each send.
- **Batching:** each task processes ≤ N candidates per tick (`LIMIT N`), ordered
  by `last_active_at`/cart-age, so a backlog drains over several ticks instead
  of one giant run. Pick N so a tick finishes well inside its interval.
- **Idempotent within a tick:** mark-as-sent (the `create_notification` write)
  happens per user inside the loop, so a mid-tick crash doesn't re-send the
  users already handled.
- **Kill switch:** a single config/feature flag (`REENGAGEMENT_ENABLED`,
  env/settings) that short-circuits all campaign tasks. Ship **off**, enable
  after push is verified (§1).
- **Error isolation:** per-candidate `try/except … continue`, matching
  `send_seller_analytics_reports`.

---

## 9. Send-time & timezone

- Quiet hours and the daily inactivity run both need the user's timezone.
  **Today there is no user timezone column.** Options:
  1. Add `users.timezone` (IANA string), default `Africa/Lagos`, populate from
     device on login/bootstrap. *(Recommended; small, reusable.)*
  2. Stopgap: assume one market timezone for all users and document it.
- Inactivity campaign: schedule the beat job to run at a fixed UTC time chosen
  to be mid-morning for the primary market (e.g. 09:00 Africa/Lagos = 08:00
  UTC), until per-user timezone exists.

---

## 10. Beat schedule entries (`main/schedules.py`)

```python
"reengage-inactive-users": {
    "task": "app.notifications.reengagement.sweep_inactive_users",
    "schedule": crontab(hour="8", minute="0"),   # ~09:00 Africa/Lagos; see §9
    "options": {"queue": "notifications"},
},
"reengage-abandoned-carts": {
    "task": "app.notifications.reengagement.sweep_abandoned_carts",
    "schedule": crontab(minute="*/20"),
    "options": {"queue": "notifications"},
},
```

(Use the existing `notifications` queue — the delivery tasks already run there.)

---

## 11. Relationship to the on-device worker

Once server-driven inactivity + cart pushes are live and verified, the mobile
`services/backgroundTasks.ts` worker is **redundant and misleading** for its two
server-covered cases (re-engagement, cart). Options:

- **Preferred:** remove the `reengagement` and `cart` branches from the device
  worker to avoid double-sending the same user two near-identical nudges (one
  server push + one local). Keep the **streak** branch only if gamification
  wants a purely-local daily nudge, acknowledging its unreliability.
- Coordinate copy so a user never gets both a server "we miss you" and a local
  "we miss you" in the same window.

This cleanup is a **follow-up**, gated on server delivery being proven. Do not
remove the device worker before the server path is verified, or we lose the
(weak) coverage we have.

---

## 12. Metrics / success criteria

Emit a counter per send (campaign, tier) and track:

- **Delivery:** pushes sent vs. Expo tickets accepted (reuse
  `PushService._prune_invalid` signal for dead tokens).
- **Open rate:** notification tap → app open. The mobile
  `addNotificationResponseReceivedListener` already fires; add an analytics
  event keyed on `data.type` so taps on re-engagement pushes are attributable.
- **Return rate:** did `last_active_at` advance within 48h of a send?
- **Opt-out rate:** marketing-toggle-off events after a campaign (guardrail —
  if this spikes, back off frequency).

Target for v1: positive return-rate lift vs. a held-out control (randomly
exclude ~10% of eligible users per campaign to measure incrementality).

---

## 13. Open questions / decisions needed

1. **Preference gate for abandoned cart** — marketing toggle, or treat as
   transactional (always send if push on)? Spec assumes marketing-gated; confirm.
2. **Add `users.timezone`?** (§9) — recommended; otherwise stopgap single TZ.
3. **T3 (30-day) promo** — does it carry a real discount code? If so this
   touches monetization/wallet and needs that team's sign-off; otherwise make
   T3 a plain "come back" with no promised incentive.
4. **Cart→order lifecycle** — is a cart cleared/deleted on successful checkout,
   or kept? Determines the "not converted" check in §6.2.
5. **Control group** — do we want held-out incrementality measurement in v1, or
   add later?

---

## 14. Build order (suggested)

1. Verify push delivery end-to-end (§1 prerequisite). **Nothing else matters
   until this is green.**
2. `users.last_active_at` column + throttled touch on bootstrap/socket (§5.1).
3. `reengagement.py` with the shared guard (`may_send`) + the two new
   `NotificationType`s, templates, channel config (§4, §7).
4. Abandoned-cart campaign + beat entry (quicker payoff, simpler targeting).
5. Inactivity campaign + beat entry.
6. Mobile deep-link cases (`reengagement_inactivity`, `cart`) + analytics on tap.
7. Enable the kill switch; watch metrics; then trim the device worker (§11).

---

## Appendix A — Reminder type catalog (survey of the whole app)

A sweep of the codebase for states that make good **proactive reminders** for
buyers and sellers. Each row lists the trigger, the real data source, the
channel, and whether it's already handled. "NEW" = not sent proactively today.

Legend: ✅ already done · 🟡 partial · 🆕 proposed new type/campaign.

### A.1 Gamification (the "like gamification" ask)

| State | Source | Status | Notes |
|-------|--------|--------|-------|
| Achievement earned (badge / tier-up / streak advance) **while away** | `app/gamification/services.py` `_push()` → `PushService.send_to_user` | ✅ | Already pushes at award time and reaches a closed app. In-app "unseen achievements" endpoint covers the celebration UI. No work needed. |
| **Streak about to break** | `UserStats.streak_days > 0` AND `active_today == False`, before the day boundary | 🆕 `STREAK_AT_RISK` | The classic Duolingo mechanic and the single highest-value gamification reminder. Only the unreliable on-device worker attempts it today. Needs a daily evening sweep in the user's timezone. |
| **Weekly leaderboard resets soon** / rank at stake | `UserStats.weekly_points`, `weekly_period`, `leaderboard.current_week_key()` | 🆕 `LEADERBOARD_WEEKLY_RESET` | e.g. "Leaderboard resets tonight — you're #4 this week." There is **no gamification beat job at all** today; the weekly reset is lazy (on next `award_points`). Pairs naturally with a proper scheduled weekly snapshot. |
| **Almost at the next tier** | `Tier.points_to_next_tier` small (e.g. ≤ 50) and user inactive | 🆕 `TIER_ALMOST_THERE` | "You're 30 points from Merchant." Fires only when the user is *not* active (otherwise it's a live tier-up, already covered). |
| **Badge almost earned** | `UserBadge.progress` near 1.0 | 🆕 `BADGE_ALMOST_THERE` | "One more sale for the Trusted Seller badge." Lower priority; heavier to compute (badge_engine). Defer unless cheap. |

> All four 🆕 types reuse the same guard/rails as §4–§8. Streak-at-risk is the
> one to build first; it's the strongest hook and the data is already on
> `UserStats`.

### A.2 Buyer reminders

| State | Source | Status | Notes |
|-------|--------|--------|-------|
| Inactive user win-back | `users.last_active_at` (§5.1) | 🆕 `REENGAGEMENT_INACTIVITY` | Spec §6.1. |
| Abandoned cart | `Cart` + `CartItem` | 🆕 `ABANDONED_CART` | Spec §6.2. |
| **Saved item / wishlist — price drop** | `SavedItem` (`content_type=product`) vs `Product.price` change | 🆕 `SAVED_ITEM_PRICE_DROP` | `saved_items` table already stores each user's wishlist. Compare against a price snapshot. High intent. |
| **Saved item — low / back in stock** | `SavedItem` + `Product.stock` / `Product.Status.OUT_OF_STOCK` | 🆕 `SAVED_ITEM_STOCK` | "An item on your wishlist is almost sold out" / "back in stock." |
| **"Still interested?" on an old save** | `SavedItem.created_at` older than N days, no order since | 🆕 (reuse `SAVED_ITEM_*` or a soft nudge) | Low priority; watch frequency cap. |
| **Buyer request expiring soon** | request expiry timestamp (requests already fire `REQUEST_EXPIRED` *after*) | 🆕 `REQUEST_EXPIRING_SOON` | A *pre*-expiry nudge is missing. "Your request for X expires in 24h." |
| **Offers waiting, unreviewed** | open request with ≥1 offer and no buyer decision for N hours | 🆕 `REQUEST_OFFERS_WAITING` | "You have 3 offers to review." `REQUEST_OFFER` fires once per offer; this chases a stalled decision. |
| **Followed seller listed something new** | `Follow` (`FollowType.CUSTOMER`) + new `Product`/`Post` | 🆕 `FOLLOWED_SELLER_NEW` | Classic social pull. Batch per buyer (one push: "3 sellers you follow posted") to respect the cap. |

### A.3 Seller reminders

| State | Source | Status | Notes |
|-------|--------|--------|-------|
| New order / fulfilment request | `FULFILMENT_REQUEST`, `ORDER_PLACED` | ✅ | Transactional, already pushes. |
| **Fulfilment response window closing** | pending `FulfilmentAllocation` with a response deadline approaching | 🆕 `FULFILMENT_REMINDER` | The initial request pushes once; a single "⏰ 1 item still needs your response (expires in 2 min)" chase would directly protect the seller's Reliability score and the buyer's order. Tight window — push only. |
| **Active listing went out of stock** | `Product.status == OUT_OF_STOCK` or `stock == 0` while `ACTIVE` | 🆕 `LISTING_OUT_OF_STOCK` | "Your product X is sold out — restock to keep it visible." Revenue-protecting. |
| **Reliability score dropped** | `SellerStats` reliability aggregate crosses a threshold | 🆕 `SELLER_RELIABILITY_DROP` | "Your reliability dropped — respond faster to stay recommended." Use sparingly (can feel punitive). |
| **Weekly sales digest (as push)** | `send_seller_analytics_reports` exists but is **email-only, monthly/quarterly** | 🟡 → 🆕 `SELLER_WEEKLY_DIGEST` | A short weekly push ("You sold 8 items for ₦X this week") is a strong seller-retention hook the current infrequent email doesn't provide. |
| **Seller inactivity** | no new listing / `last_active_at` for N days, has an active shop | 🆕 `SELLER_INACTIVITY` | Seller-flavored win-back, separate copy from buyer inactivity. |
| **Draft / incomplete listing** | product in a draft/non-active state, untouched for N days | 🆕 `LISTING_DRAFT_REMINDER` | "Finish listing X to start selling." Only if a draft state exists — confirm in `app/products`. |

### A.4 Already-covered (no action)

- All transactional events (orders, payments, offers, chat, wallet, delivery,
  seller application, moderation) — already push via `CHANNEL_CONFIG`.
- Live gamification wins (badge/tier/streak **advance**) — already push.

### A.5 Recommended first wave (highest value / lowest cost)

1. **`STREAK_AT_RISK`** — biggest retention lever, data already on `UserStats`.
2. **`ABANDONED_CART`** — revenue, high intent (already in §6.2).
3. **`SAVED_ITEM_PRICE_DROP`** — high intent, `saved_items` already exists.
4. **`FULFILMENT_REMINDER`** — protects reliability + order success.
5. **`SELLER_WEEKLY_DIGEST`** — cheap seller retention, reuses analytics query.

The rest are a sensible second wave once the rails, caps, and metrics from the
core spec are proven in production. Every one of these reuses the §4–§8
machinery (new `NotificationType` + template + `CHANNEL_CONFIG` entry + a
candidate query + the shared guard) — no new delivery code.
