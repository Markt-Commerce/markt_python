"""Server-driven re-engagement / reminder campaigns.

Scheduled Celery tasks that detect lifecycle states (inactivity, abandoned
cart, streak-at-risk, wishlist price drops, pending fulfilment, weekly seller
activity) and send a push through the existing notification pipeline. Unlike
every other notification in this app these are *proactive* -- not a reaction to
something that happened to the user -- so they live here rather than at a call
site, and they run on Celery beat (see main/schedules.py).

Design: docs/REENGAGEMENT_NOTIFICATIONS_SPEC.md.

Each task:
  * no-ops unless REENGAGEMENT_ENABLED is set (kill switch; ship OFF),
  * selects candidates in bounded batches,
  * runs every candidate through the shared guard (preferences, quiet hours,
    frequency cap, per-campaign cooldown, idempotency),
  * delivers via NotificationService.create_notification -- the same fan-out
    (WebSocket/push/email + Expo + preference gating) every other notification
    uses. No new delivery code.
  * isolates per-candidate errors and continues.
"""

import os
import logging
from datetime import datetime, timedelta, date

from main.workers import celery_app
from app.libs.session import session_scope, read_scope
from app.libs.market_time import market_now, market_today

from .models import Notification, NotificationType
from .services import NotificationService

logger = logging.getLogger(__name__)

# How many candidates one tick processes. A backlog drains over several ticks
# rather than stalling a worker on a single giant run.
BATCH_LIMIT = 500

# Marketing-class reminders count against the cross-campaign frequency cap.
# Operational reminders (fulfilment response, seller business digest) do not --
# they are not "marketing", and each carries its own cooldown.
_MARKETING_TYPES = (
    NotificationType.REENGAGEMENT_INACTIVITY,
    NotificationType.ABANDONED_CART,
    NotificationType.STREAK_AT_RISK,
    NotificationType.SAVED_ITEM_SALE,
    NotificationType.SAVED_ITEM_STOCK,
    NotificationType.FOLLOWED_SELLER_NEW,
    NotificationType.SELLER_INACTIVITY,
    NotificationType.TIER_ALMOST_THERE,
    NotificationType.LEADERBOARD_WEEKLY_RESET,
)

# Quiet hours (market timezone, single-market stopgap).
QUIET_START_HOUR = 21  # 21:00
QUIET_END_HOUR = 8  # 08:00

# Cross-campaign frequency caps on marketing-class reminders.
_CAP_PER_24H = 1
_CAP_PER_7D = 3


def _enabled() -> bool:
    return os.getenv("REENGAGEMENT_ENABLED", "false").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _in_quiet_hours() -> bool:
    hour = market_now().hour
    if QUIET_START_HOUR > QUIET_END_HOUR:  # window crosses midnight
        return hour >= QUIET_START_HOUR or hour < QUIET_END_HOUR
    return QUIET_END_HOUR > hour >= QUIET_START_HOUR


def _sent_within(session, user_id: str, ntype: NotificationType, hours: float) -> bool:
    """True if a notification of this type was created for the user recently."""
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    return (
        session.query(Notification.id)
        .filter(
            Notification.user_id == user_id,
            Notification.type == ntype,
            Notification.created_at >= cutoff,
        )
        .first()
        is not None
    )


def _marketing_count(session, user_id: str, hours: float) -> int:
    cutoff = datetime.utcnow() - timedelta(hours=hours)
    return (
        session.query(Notification.id)
        .filter(
            Notification.user_id == user_id,
            Notification.type.in_(_MARKETING_TYPES),
            Notification.created_at >= cutoff,
        )
        .count()
    )


def _may_send(
    session,
    user_id: str,
    ntype: NotificationType,
    cooldown_hours: float,
    *,
    respect_quiet_hours: bool = True,
    respect_frequency_cap: bool = True,
) -> bool:
    """The shared guard applied to every candidate before a send."""
    if respect_quiet_hours and _in_quiet_hours():
        return False
    # Per-campaign cooldown / idempotency (via the notifications table; no
    # separate send-log table -- see spec §5.2A).
    if _sent_within(session, user_id, ntype, cooldown_hours):
        return False
    if respect_frequency_cap:
        if _marketing_count(session, user_id, 24) >= _CAP_PER_24H:
            return False
        if _marketing_count(session, user_id, 24 * 7) >= _CAP_PER_7D:
            return False
    return True


def _eligible_user(session, user_id: str, *, require_marketing: bool) -> bool:
    """Account-level eligibility + preference gate.

    Pre-filters so we don't write a Notification row (and bump the in-app bell)
    for someone who has push off or, for marketing reminders, marketing off.
    push_notifications is re-checked downstream in send_push_notification; the
    marketing gate is NOT, so it must happen here.
    """
    from app.users.models import User

    user = session.query(User).get(user_id)
    if not user:
        return False
    if user.deleted_at or user.banned_at or user.suspended_at:
        return False
    if user.is_active is False:
        return False
    settings = user.settings
    # Defaults mirror the UserSettings column defaults (push on, marketing off)
    # for the rare account with no settings row yet.
    push_on = settings.push_notifications if settings else True
    marketing_on = settings.marketing_notifications if settings else False
    if not push_on:
        return False
    if require_marketing and not marketing_on:
        return False
    return True


def _send(
    user_id: str,
    ntype: NotificationType,
    *,
    message: str,
    title: str = None,
    reference_type: str = None,
    reference_id: str = None,
    extra: dict = None,
) -> None:
    meta = {"message": message}
    if title:
        meta["title"] = title
    if extra:
        meta.update(extra)
    NotificationService.create_notification(
        user_id=user_id,
        notification_type=ntype,
        reference_type=reference_type,
        reference_id=reference_id,
        metadata_=meta,
    )


def _ngn(amount) -> str:
    """Format a money amount for notification copy."""
    try:
        return f"₦{int(round(float(amount))):,}"
    except (TypeError, ValueError):
        return "₦0"


# --------------------------------------------------------------------------- #
# 1. Inactivity win-back
# --------------------------------------------------------------------------- #
_INACTIVITY_TIERS = (
    {
        "key": "T1",
        "min_days": 3,
        "max_days": 7,
        "cooldown_hours": 24 * 14,
        "title": "We miss you at Markt 👀",
        "message": "See what's new in your feed and the sellers near you.",
    },
    {
        "key": "T2",
        "min_days": 7,
        "max_days": 30,
        "cooldown_hours": 24 * 14,
        "title": "Still thinking it over?",
        "message": "New sellers and products have popped up near you this week.",
    },
    {
        "key": "T3",
        "min_days": 30,
        "max_days": 90,
        "cooldown_hours": 24 * 30,
        "title": "Your Markt is waiting",
        "message": "Your feed, niches and saved items are right where you left them.",
    },
)


@celery_app.task(queue="notifications")
def sweep_inactive_users():
    """Daily tiered win-back for users with no activity for 3 / 7 / 30 days."""
    if not _enabled():
        return
    from app.users.models import User, UserSettings

    sent = 0
    for tier in _INACTIVITY_TIERS:
        try:
            now = datetime.utcnow()
            lower = now - timedelta(days=tier["max_days"])  # most inactive end
            upper = now - timedelta(days=tier["min_days"])  # least inactive end
            with session_scope() as session:
                candidates = (
                    session.query(User.id)
                    .outerjoin(UserSettings, UserSettings.user_id == User.id)
                    .filter(
                        User.last_active_at.isnot(None),
                        User.last_active_at > lower,
                        User.last_active_at <= upper,
                        User.deleted_at.is_(None),
                        User.banned_at.is_(None),
                        User.suspended_at.is_(None),
                        User.is_active.isnot(False),
                        # push on (default True when no settings row)
                        (UserSettings.push_notifications.is_(True))
                        | (UserSettings.user_id.is_(None)),
                        # marketing on (default False when no settings row)
                        UserSettings.marketing_notifications.is_(True),
                    )
                    .limit(BATCH_LIMIT)
                    .all()
                )
                user_ids = [row[0] for row in candidates]

            for user_id in user_ids:
                try:
                    with session_scope() as session:
                        if not _eligible_user(
                            session, user_id, require_marketing=True
                        ):
                            continue
                        if not _may_send(
                            session,
                            user_id,
                            NotificationType.REENGAGEMENT_INACTIVITY,
                            tier["cooldown_hours"],
                        ):
                            continue
                    _send(
                        user_id,
                        NotificationType.REENGAGEMENT_INACTIVITY,
                        title=tier["title"],
                        message=tier["message"],
                        extra={"tier": tier["key"]},
                    )
                    sent += 1
                except Exception as e:  # pragma: no cover - defensive
                    logger.error("inactivity reminder failed for %s: %s", user_id, e)
        except Exception as e:
            logger.error("inactivity tier %s failed: %s", tier["key"], e)
    logger.info("sweep_inactive_users sent %s reminders", sent)


# --------------------------------------------------------------------------- #
# 2. Abandoned cart
# --------------------------------------------------------------------------- #
# Nudge a cart whose last item was added between 1h and 72h ago. The lower
# bound gives the buyer time to check out on their own; the upper bound stops
# us chasing a cart they clearly aren't coming back to this week.
_CART_MIN_AGE_HOURS = 1
_CART_MAX_AGE_HOURS = 72


@celery_app.task(queue="notifications")
def sweep_abandoned_carts():
    """Nudge buyers who left items in their cart without checking out."""
    if not _enabled():
        return
    from sqlalchemy import func
    from app.cart.models import Cart, CartItem
    from app.users.models import Buyer

    now = datetime.utcnow()
    sent = 0
    try:
        with read_scope() as session:
            # Carts that still have items, aren't expired, and whose most
            # recent item was added inside the nudge window.
            rows = (
                session.query(
                    Cart.id,
                    Buyer.user_id,
                    func.count(CartItem.id),
                    func.max(CartItem.created_at),
                )
                .join(Buyer, Buyer.id == Cart.buyer_id)
                .join(CartItem, CartItem.cart_id == Cart.id)
                .filter(Cart.expires_at > now)
                .group_by(Cart.id, Buyer.user_id)
                .having(
                    func.max(CartItem.created_at)
                    <= now - timedelta(hours=_CART_MIN_AGE_HOURS)
                )
                .having(
                    func.max(CartItem.created_at)
                    >= now - timedelta(hours=_CART_MAX_AGE_HOURS)
                )
                .limit(BATCH_LIMIT)
                .all()
            )
    except Exception as e:
        logger.error("sweep_abandoned_carts query failed: %s", e)
        return

    for cart_id, user_id, item_count, _last in rows:
        if not user_id:
            continue
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=False):
                    continue
                # Don't re-nudge the same cart within 24h.
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.ABANDONED_CART,
                    cooldown_hours=24,
                ):
                    continue
            msg = (
                "You left an item in your cart — check out before it's gone."
                if item_count == 1
                else f"You left {item_count} items in your cart — check out before they're gone."
            )
            _send(
                user_id,
                NotificationType.ABANDONED_CART,
                message=msg,
                reference_type="cart",
                reference_id=str(cart_id),
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("abandoned-cart reminder failed for %s: %s", user_id, e)
    logger.info("sweep_abandoned_carts sent %s reminders", sent)


# --------------------------------------------------------------------------- #
# 3. Streak at risk
# --------------------------------------------------------------------------- #
# Only nudge streaks worth protecting -- a 1- or 2-day "streak" isn't.
_STREAK_MIN_DAYS = 3


@celery_app.task(queue="notifications")
def sweep_streak_at_risk():
    """Evening nudge for users whose daily-login streak breaks at midnight.

    Target: active yesterday (market day) but not yet today, so the streak is
    intact but will reset if they don't show up. Scheduled for the evening so
    there's still time to act (see main/schedules.py).
    """
    if not _enabled():
        return
    from app.gamification.models import UserStats

    yesterday: date = market_today() - timedelta(days=1)
    sent = 0
    try:
        with read_scope() as session:
            rows = (
                session.query(UserStats.user_id, UserStats.streak_days)
                .filter(
                    UserStats.streak_days >= _STREAK_MIN_DAYS,
                    UserStats.last_active_date == yesterday,
                )
                .limit(BATCH_LIMIT)
                .all()
            )
    except Exception as e:
        logger.error("sweep_streak_at_risk query failed: %s", e)
        return

    for user_id, streak_days in rows:
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=True):
                    continue
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.STREAK_AT_RISK,
                    cooldown_hours=20,
                ):
                    continue
            _send(
                user_id,
                NotificationType.STREAK_AT_RISK,
                message=(
                    f"Your {streak_days}-day streak ends tonight. "
                    "Open Markt to keep it going!"
                ),
                extra={"streak_days": streak_days},
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("streak reminder failed for %s: %s", user_id, e)
    logger.info("sweep_streak_at_risk sent %s reminders", sent)


# --------------------------------------------------------------------------- #
# 4. Saved-item (wishlist) price drop
# --------------------------------------------------------------------------- #
@celery_app.task(queue="notifications")
def sweep_saved_item_sales():
    """Tell buyers when a product on their wishlist is on sale.

    "On sale" = an active, in-stock product whose price is below its
    compare_at_price. Uses compare_at_price rather than a per-save snapshot, so
    no extra table is needed for v1. One item per user per run (the best
    discount) to respect the frequency cap.
    """
    if not _enabled():
        return
    from app.socials.models import SavedItem, SavedItemType
    from app.products.models import Product

    sent = 0
    try:
        with read_scope() as session:
            rows = (
                session.query(
                    SavedItem.user_id,
                    Product.id,
                    Product.name,
                    Product.price,
                    Product.compare_at_price,
                )
                .join(Product, Product.id == SavedItem.content_id)
                .filter(
                    SavedItem.content_type == SavedItemType.PRODUCT,
                    Product.status == Product.Status.ACTIVE,
                    Product.stock > 0,
                    Product.compare_at_price.isnot(None),
                    Product.price < Product.compare_at_price,
                )
                .order_by(
                    SavedItem.user_id,
                    (Product.compare_at_price - Product.price).desc(),
                )
                .limit(BATCH_LIMIT)
                .all()
            )
    except Exception as e:
        logger.error("sweep_saved_item_sales query failed: %s", e)
        return

    # One per user per run -- the first row per user is the biggest discount
    # thanks to the ORDER BY above.
    seen = set()
    for user_id, product_id, name, price, compare_at in rows:
        if user_id in seen:
            continue
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=False):
                    continue
                # Don't repeat the same product's sale to the same user for a week.
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.SAVED_ITEM_SALE,
                    cooldown_hours=24 * 7,
                ):
                    continue
            seen.add(user_id)
            _send(
                user_id,
                NotificationType.SAVED_ITEM_SALE,
                message=(
                    f"{name} on your wishlist is now {_ngn(price)} "
                    f"(was {_ngn(compare_at)})."
                ),
                reference_type="product",
                reference_id=str(product_id),
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("saved-item reminder failed for %s: %s", user_id, e)
    logger.info("sweep_saved_item_sales sent %s reminders", sent)


# --------------------------------------------------------------------------- #
# 5. Fulfilment response reminder (seller, operational)
# --------------------------------------------------------------------------- #
# A last-chance chase when a seller's response window is about to close. The
# first FULFILMENT_REQUEST already pushed; this catches the seller who hasn't
# acted and is about to lose the item (and take a Reliability hit) for it.
_FULFILMENT_WARN_SECONDS = 90


@celery_app.task(queue="notifications")
def sweep_fulfilment_reminders():
    """Chase sellers whose fulfilment response deadline is seconds away."""
    if not _enabled():
        return
    from collections import defaultdict
    from app.fulfilment.models import (
        FulfilmentAllocation,
        FulfilmentAllocationStatus,
    )
    from app.users.models import Seller

    now = datetime.utcnow()
    horizon = now + timedelta(seconds=_FULFILMENT_WARN_SECONDS)
    per_seller = defaultdict(int)
    try:
        with read_scope() as session:
            rows = (
                session.query(Seller.user_id)
                .join(
                    FulfilmentAllocation,
                    FulfilmentAllocation.seller_id == Seller.id,
                )
                .filter(
                    FulfilmentAllocation.status
                    == FulfilmentAllocationStatus.AWAITING_SELLER,
                    FulfilmentAllocation.seller_response_deadline > now,
                    FulfilmentAllocation.seller_response_deadline <= horizon,
                )
                .limit(BATCH_LIMIT)
                .all()
            )
        for (user_id,) in rows:
            if user_id:
                per_seller[user_id] += 1
    except Exception as e:
        logger.error("sweep_fulfilment_reminders query failed: %s", e)
        return

    sent = 0
    for user_id, count in per_seller.items():
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=False):
                    continue
                # Operational: bypass quiet hours and the marketing cap, but
                # don't chase the same seller more than once every ~3 min.
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.FULFILMENT_REMINDER,
                    cooldown_hours=3 / 60,
                    respect_quiet_hours=False,
                    respect_frequency_cap=False,
                ):
                    continue
            msg = (
                "1 order needs your response in the next minute."
                if count == 1
                else f"{count} orders need your response in the next minute."
            )
            _send(
                user_id,
                NotificationType.FULFILMENT_REMINDER,
                message=msg,
                reference_type="fulfilment_allocation",
                reference_id="pending",
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("fulfilment reminder failed for %s: %s", user_id, e)
    logger.info("sweep_fulfilment_reminders sent %s reminders", sent)


# --------------------------------------------------------------------------- #
# 6. Seller weekly digest (operational)
# --------------------------------------------------------------------------- #
@celery_app.task(queue="notifications")
def sweep_seller_weekly_digest():
    """A short weekly 'here's how you did' push for active sellers with sales.

    Sellers with no sales last week are skipped -- "you sold nothing" is not a
    message worth pushing. Heavier than the other campaigns (per-seller
    aggregate), so it runs once a week.
    """
    if not _enabled():
        return
    from sqlalchemy import func
    from app.users.models import Seller
    from app.orders.models import Order, OrderItem, OrderStatus

    since = datetime.utcnow() - timedelta(days=7)
    sent = 0
    try:
        with read_scope() as session:
            seller_ids = [
                row[0]
                for row in session.query(Seller.id)
                .filter(Seller.is_active.isnot(False))
                .limit(BATCH_LIMIT)
                .all()
            ]
            if not seller_ids:
                logger.info("sweep_seller_weekly_digest: no active sellers")
                return
            # Per-seller sales over the last week, in one grouped query.
            agg = dict(
                (sid, (orders, revenue))
                for sid, orders, revenue in session.query(
                    OrderItem.seller_id,
                    func.count(func.distinct(Order.id)),
                    func.coalesce(
                        func.sum(OrderItem.price * OrderItem.quantity), 0
                    ),
                )
                .join(Order, Order.id == OrderItem.order_id)
                .filter(
                    OrderItem.seller_id.in_(seller_ids),
                    Order.created_at >= since,
                    Order.status.in_(
                        [
                            OrderStatus.PROCESSING,
                            OrderStatus.SHIPPED,
                            OrderStatus.DELIVERED,
                        ]
                    ),
                )
                .group_by(OrderItem.seller_id)
                .all()
            )
            if not agg:
                logger.info("sweep_seller_weekly_digest: no sales last week")
                return
            # Map seller.id -> user_id for the sellers that actually sold.
            user_by_seller = dict(
                session.query(Seller.id, Seller.user_id)
                .filter(Seller.id.in_(list(agg.keys())))
                .all()
            )
    except Exception as e:
        logger.error("sweep_seller_weekly_digest query failed: %s", e)
        return

    for seller_id, (orders, revenue) in agg.items():
        user_id = user_by_seller.get(seller_id)
        if not user_id or not orders:
            continue
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=False):
                    continue
                # Once a week, operational.
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.SELLER_WEEKLY_DIGEST,
                    cooldown_hours=24 * 6,
                    respect_quiet_hours=False,
                    respect_frequency_cap=False,
                ):
                    continue
            item_word = "item" if orders == 1 else "items"
            _send(
                user_id,
                NotificationType.SELLER_WEEKLY_DIGEST,
                message=(
                    f"You sold {orders} {item_word} for {_ngn(revenue)} last week. "
                    "Open your dashboard to see more."
                ),
                reference_type="seller_dashboard",
                reference_id=str(seller_id),
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("weekly digest failed for %s: %s", user_id, e)
    logger.info("sweep_seller_weekly_digest sent %s digests", sent)


# =========================================================================== #
# Second wave
# =========================================================================== #

# A wishlist item is "almost sold out" at or below this many units.
_LOW_STOCK_THRESHOLD = 3


@celery_app.task(queue="notifications")
def sweep_saved_item_stock():
    """Tell buyers when a product on their wishlist is running low."""
    if not _enabled():
        return
    from app.socials.models import SavedItem, SavedItemType
    from app.products.models import Product

    sent = 0
    try:
        with read_scope() as session:
            rows = (
                session.query(
                    SavedItem.user_id, Product.id, Product.name, Product.stock
                )
                .join(Product, Product.id == SavedItem.content_id)
                .filter(
                    SavedItem.content_type == SavedItemType.PRODUCT,
                    Product.status == Product.Status.ACTIVE,
                    Product.stock > 0,
                    Product.stock <= _LOW_STOCK_THRESHOLD,
                )
                .order_by(SavedItem.user_id, Product.stock.asc())
                .limit(BATCH_LIMIT)
                .all()
            )
    except Exception as e:
        logger.error("sweep_saved_item_stock query failed: %s", e)
        return

    seen = set()
    for user_id, product_id, name, stock in rows:
        if user_id in seen:
            continue
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=False):
                    continue
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.SAVED_ITEM_STOCK,
                    cooldown_hours=24 * 7,
                ):
                    continue
            seen.add(user_id)
            _send(
                user_id,
                NotificationType.SAVED_ITEM_STOCK,
                message=(
                    f"{name} on your wishlist is almost sold out — "
                    f"only {stock} left."
                ),
                reference_type="product",
                reference_id=str(product_id),
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("saved-item stock reminder failed for %s: %s", user_id, e)
    logger.info("sweep_saved_item_stock sent %s reminders", sent)


@celery_app.task(queue="notifications")
def sweep_expiring_requests():
    """Warn buyers whose open request lapses within 24h (operational)."""
    if not _enabled():
        return
    from app.requests.models import BuyerRequest, RequestStatus

    now = datetime.utcnow()
    horizon = now + timedelta(hours=24)
    sent = 0
    try:
        with read_scope() as session:
            rows = (
                session.query(
                    BuyerRequest.user_id, BuyerRequest.id, BuyerRequest.title
                )
                .filter(
                    BuyerRequest.status == RequestStatus.OPEN,
                    BuyerRequest.expires_at.isnot(None),
                    BuyerRequest.expires_at > now,
                    BuyerRequest.expires_at <= horizon,
                )
                .order_by(BuyerRequest.user_id, BuyerRequest.expires_at.asc())
                .limit(BATCH_LIMIT)
                .all()
            )
    except Exception as e:
        logger.error("sweep_expiring_requests query failed: %s", e)
        return

    seen = set()
    for user_id, request_id, title in rows:
        if user_id in seen:
            continue
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=False):
                    continue
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.REQUEST_EXPIRING_SOON,
                    cooldown_hours=24,
                    respect_frequency_cap=False,
                ):
                    continue
            seen.add(user_id)
            _send(
                user_id,
                NotificationType.REQUEST_EXPIRING_SOON,
                message=f"Your request '{title}' expires in less than 24 hours.",
                reference_type="request",
                reference_id=str(request_id),
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("expiring-request reminder failed for %s: %s", user_id, e)
    logger.info("sweep_expiring_requests sent %s reminders", sent)


@celery_app.task(queue="notifications")
def sweep_requests_with_waiting_offers():
    """Nudge buyers sitting on unreviewed offers (operational).

    An open request at least a few hours old with pending offers and no
    accepted one -- the buyer's decision has stalled.
    """
    if not _enabled():
        return
    from sqlalchemy import func
    from app.requests.models import BuyerRequest, SellerOffer, OfferStatus, RequestStatus

    now = datetime.utcnow()
    settled = now - timedelta(hours=6)  # give the buyer time before nudging
    sent = 0
    try:
        with read_scope() as session:
            # Requests with at least one PENDING offer. "No accepted offer" is
            # implied by the request still being OPEN (acceptance closes it).
            rows = (
                session.query(
                    BuyerRequest.user_id,
                    BuyerRequest.id,
                    BuyerRequest.title,
                    func.count(SellerOffer.id),
                )
                .join(SellerOffer, SellerOffer.request_id == BuyerRequest.id)
                .filter(
                    BuyerRequest.status == RequestStatus.OPEN,
                    BuyerRequest.created_at <= settled,
                    SellerOffer.status == OfferStatus.PENDING,
                )
                .group_by(BuyerRequest.user_id, BuyerRequest.id, BuyerRequest.title)
                .order_by(BuyerRequest.user_id)
                .limit(BATCH_LIMIT)
                .all()
            )
    except Exception as e:
        logger.error("sweep_requests_with_waiting_offers query failed: %s", e)
        return

    seen = set()
    for user_id, request_id, title, offer_count in rows:
        if user_id in seen:
            continue
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=False):
                    continue
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.REQUEST_OFFERS_WAITING,
                    cooldown_hours=48,
                    respect_frequency_cap=False,
                ):
                    continue
            seen.add(user_id)
            offer_word = "offer" if offer_count == 1 else "offers"
            _send(
                user_id,
                NotificationType.REQUEST_OFFERS_WAITING,
                message=(
                    f"You have {offer_count} {offer_word} to review on "
                    f"'{title}'. Pick one before it closes."
                ),
                reference_type="request",
                reference_id=str(request_id),
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("offers-waiting reminder failed for %s: %s", user_id, e)
    logger.info("sweep_requests_with_waiting_offers sent %s reminders", sent)


@celery_app.task(queue="notifications")
def sweep_followed_seller_new():
    """Tell buyers when a seller they follow lists something new (last 24h)."""
    if not _enabled():
        return
    from app.socials.models import Follow, FollowType
    from app.products.models import Product
    from app.users.models import Seller

    since = datetime.utcnow() - timedelta(hours=24)
    sent = 0
    try:
        with read_scope() as session:
            rows = (
                session.query(
                    Follow.follower_id,
                    Product.id,
                    Product.name,
                    Product.created_at,
                )
                .join(Seller, Seller.user_id == Follow.followee_id)
                .join(Product, Product.seller_id == Seller.id)
                .filter(
                    Follow.follow_type == FollowType.CUSTOMER,
                    Product.status == Product.Status.ACTIVE,
                    Product.created_at >= since,
                )
                .order_by(Follow.follower_id, Product.created_at.desc())
                .limit(BATCH_LIMIT)
                .all()
            )
    except Exception as e:
        logger.error("sweep_followed_seller_new query failed: %s", e)
        return

    # Aggregate per follower: newest product first thanks to the ORDER BY.
    from collections import OrderedDict

    by_user = OrderedDict()
    for follower_id, product_id, name, _created in rows:
        entry = by_user.setdefault(follower_id, {"count": 0, "product": None})
        entry["count"] += 1
        if entry["product"] is None:
            entry["product"] = (product_id, name)

    for user_id, entry in by_user.items():
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=True):
                    continue
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.FOLLOWED_SELLER_NEW,
                    cooldown_hours=24,
                ):
                    continue
            product_id, name = entry["product"]
            msg = (
                f"A seller you follow just listed {name}."
                if entry["count"] == 1
                else f"Sellers you follow listed {entry['count']} new items."
            )
            _send(
                user_id,
                NotificationType.FOLLOWED_SELLER_NEW,
                message=msg,
                reference_type="product",
                reference_id=str(product_id),
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("followed-seller reminder failed for %s: %s", user_id, e)
    logger.info("sweep_followed_seller_new sent %s reminders", sent)


@celery_app.task(queue="notifications")
def sweep_out_of_stock_listings():
    """Tell sellers when an active listing has sold out (operational)."""
    if not _enabled():
        return
    from collections import defaultdict
    from app.products.models import Product
    from app.users.models import Seller

    sent = 0
    per_seller = defaultdict(lambda: {"count": 0, "name": None})
    try:
        with read_scope() as session:
            rows = (
                session.query(Seller.user_id, Product.name)
                .join(Product, Product.seller_id == Seller.id)
                .filter(
                    (Product.status == Product.Status.OUT_OF_STOCK)
                    | (
                        (Product.status == Product.Status.ACTIVE)
                        & (Product.stock <= 0)
                    )
                )
                .limit(BATCH_LIMIT)
                .all()
            )
        for user_id, name in rows:
            if not user_id:
                continue
            entry = per_seller[user_id]
            entry["count"] += 1
            if entry["name"] is None:
                entry["name"] = name
    except Exception as e:
        logger.error("sweep_out_of_stock_listings query failed: %s", e)
        return

    for user_id, entry in per_seller.items():
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=False):
                    continue
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.LISTING_OUT_OF_STOCK,
                    cooldown_hours=24 * 3,
                    respect_frequency_cap=False,
                ):
                    continue
            msg = (
                f"'{entry['name']}' is out of stock — restock to keep selling."
                if entry["count"] == 1
                else f"{entry['count']} of your listings are out of stock."
            )
            _send(
                user_id,
                NotificationType.LISTING_OUT_OF_STOCK,
                message=msg,
                reference_type="seller_dashboard",
                reference_id="inventory",
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("out-of-stock reminder failed for %s: %s", user_id, e)
    logger.info("sweep_out_of_stock_listings sent %s reminders", sent)


# Sellers inactive this long (but not longer) get one win-back.
_SELLER_INACTIVE_MIN_DAYS = 14
_SELLER_INACTIVE_MAX_DAYS = 60


@celery_app.task(queue="notifications")
def sweep_inactive_sellers():
    """Win-back for sellers with an active shop who've gone quiet."""
    if not _enabled():
        return
    from app.users.models import User, UserSettings, Seller

    now = datetime.utcnow()
    lower = now - timedelta(days=_SELLER_INACTIVE_MAX_DAYS)
    upper = now - timedelta(days=_SELLER_INACTIVE_MIN_DAYS)
    sent = 0
    try:
        with session_scope() as session:
            candidates = (
                session.query(User.id)
                .join(Seller, Seller.user_id == User.id)
                .outerjoin(UserSettings, UserSettings.user_id == User.id)
                .filter(
                    Seller.is_active.isnot(False),
                    User.last_active_at.isnot(None),
                    User.last_active_at > lower,
                    User.last_active_at <= upper,
                    User.deleted_at.is_(None),
                    User.banned_at.is_(None),
                    User.suspended_at.is_(None),
                    UserSettings.marketing_notifications.is_(True),
                )
                .limit(BATCH_LIMIT)
                .all()
            )
            user_ids = [row[0] for row in candidates]
    except Exception as e:
        logger.error("sweep_inactive_sellers query failed: %s", e)
        return

    for user_id in user_ids:
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=True):
                    continue
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.SELLER_INACTIVITY,
                    cooldown_hours=24 * 21,
                ):
                    continue
            _send(
                user_id,
                NotificationType.SELLER_INACTIVITY,
                title="Your shop misses customers",
                message=(
                    "List something new or restock — buyers are searching "
                    "near you right now."
                ),
                reference_type="seller_dashboard",
                reference_id="home",
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("seller win-back failed for %s: %s", user_id, e)
    logger.info("sweep_inactive_sellers sent %s reminders", sent)


# How close to the next tier counts as "almost there".
_TIER_NUDGE_WITHIN_POINTS = 50


@celery_app.task(queue="notifications")
def sweep_tier_almost_there():
    """Nudge users who are within reach of the next gamification tier.

    Targets users not active today (so it pulls them back), with a non-zero
    points balance; the exact gap is computed in Python from lifetime_points.
    """
    if not _enabled():
        return
    from app.gamification.models import UserStats
    from app.gamification import tier_engine

    today = market_today()
    sent = 0
    try:
        with read_scope() as session:
            rows = (
                session.query(UserStats.user_id, UserStats.lifetime_points)
                .filter(
                    UserStats.lifetime_points > 0,
                    (UserStats.last_active_date.is_(None))
                    | (UserStats.last_active_date < today),
                )
                .order_by(UserStats.lifetime_points.desc())
                .limit(BATCH_LIMIT)
                .all()
            )
    except Exception as e:
        logger.error("sweep_tier_almost_there query failed: %s", e)
        return

    for user_id, lifetime_points in rows:
        try:
            tp = tier_engine.tier_progress(int(lifetime_points or 0))
            gap = tp.get("points_to_next_tier") or 0
            nxt = tp.get("next")
            if not nxt or gap <= 0 or gap > _TIER_NUDGE_WITHIN_POINTS:
                continue
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=True):
                    continue
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.TIER_ALMOST_THERE,
                    cooldown_hours=24 * 14,
                ):
                    continue
            _send(
                user_id,
                NotificationType.TIER_ALMOST_THERE,
                message=(
                    f"You're only {gap} points from {nxt['name']}. "
                    "A little more activity gets you there."
                ),
                extra={"points_to_next": int(gap), "next_tier": nxt.get("tier")},
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("tier nudge failed for %s: %s", user_id, e)
    logger.info("sweep_tier_almost_there sent %s reminders", sent)


@celery_app.task(queue="notifications")
def sweep_leaderboard_reset():
    """Weekly: remind users who scored this week before the leaderboard resets."""
    if not _enabled():
        return
    from app.gamification.models import UserStats
    from app.gamification import leaderboard

    week = leaderboard.current_week_key()
    sent = 0
    try:
        with read_scope() as session:
            rows = (
                session.query(UserStats.user_id, UserStats.weekly_points)
                .filter(
                    UserStats.weekly_points > 0,
                    UserStats.weekly_period == week,
                )
                .order_by(UserStats.weekly_points.desc())
                .limit(BATCH_LIMIT)
                .all()
            )
    except Exception as e:
        logger.error("sweep_cleaderboard_reset query failed: %s", e)
        return

    for user_id, weekly_points in rows:
        try:
            with session_scope() as session:
                if not _eligible_user(session, user_id, require_marketing=True):
                    continue
                if not _may_send(
                    session,
                    user_id,
                    NotificationType.LEADERBOARD_WEEKLY_RESET,
                    cooldown_hours=24 * 6,
                ):
                    continue
            _send(
                user_id,
                NotificationType.LEADERBOARD_WEEKLY_RESET,
                message=(
                    f"The weekly leaderboard resets tonight — you've earned "
                    f"{weekly_points} points this week. Climb higher before it does!"
                ),
                extra={"weekly_points": int(weekly_points)},
            )
            sent += 1
        except Exception as e:  # pragma: no cover - defensive
            logger.error("leaderboard reset reminder failed for %s: %s", user_id, e)
    logger.info("sweep_leaderboard_reset sent %s reminders", sent)
