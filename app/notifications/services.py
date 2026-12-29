# python imports
import logging
from typing import Optional, Dict, Any, List
from enum import Enum

# package imports
from sqlalchemy.exc import SQLAlchemyError

# project imports
from external.redis import redis_client
from app.libs.money import json_safe
from app.libs.session import session_scope
from app.libs.pagination import Paginator
from app.libs.errors import NotFoundError
from app.libs.email_service import email_service

# app imports
from .models import Notification, NotificationType

logger = logging.getLogger(__name__)


class DeliveryChannel(Enum):
    WEBSOCKET = "websocket"
    PUSH = "push"
    EMAIL = "email"


class _Blanks(dict):
    """Formatting that leaves unknown placeholders blank instead of raising."""

    def __missing__(self, key):  # pragma: no cover - trivial
        return ""


def _owner_column(owner_id: str) -> str:
    """The Notification column an id is stored in -- see
    NotificationService._owner_filter for why the prefix is enough."""
    return "delivery_user_id" if str(owner_id).startswith("DEL_") else "user_id"


# The buyer-facing name for each order status. "ready_for_delivery" is a
# column value, not something to put on someone's lock screen.
_STATUS_WORDS = {
    "pending_payment": "awaiting payment",
    "processing": "confirmed",
    "ready_for_delivery": "packed and waiting for a rider",
    "shipped": "on its way to you",
    "delivered": "delivered",
    "cancelled": "cancelled",
    "returned": "returned",
    "failed": "failed",
}


def _human_status(status: str) -> str:
    """A status a person can read. Unknown values lose their underscores
    rather than being dropped, so a new status still reads as English."""
    text = str(status or "").strip()
    return _STATUS_WORDS.get(text.lower(), text.replace("_", " "))


class NotificationService:
    # Events that must reach the account owner even when they opted out of
    # optional mail. These are service messages, not marketing.
    TRANSACTIONAL_EMAIL_TYPES = {
        NotificationType.ORDER_UPDATE,
        NotificationType.SHIPMENT_UPDATE,
        NotificationType.SYSTEM_ALERT,
        NotificationType.REQUEST_OFFER,
        NotificationType.OFFER_ACCEPTED,
        NotificationType.ORDER_PLACED,
        NotificationType.PAYMENT_SUCCESS,
        NotificationType.PAYMENT_FAILED,
        NotificationType.ITEM_UNFULFILLED,
        NotificationType.ORDER_CANCELLED,
        NotificationType.DELIVERY_FAILED,
        NotificationType.REFUND_ISSUED,
        NotificationType.SUBSTITUTION_APPROVAL_REQUIRED,
        # A seller application decision is an account-state change the applicant
        # is waiting on, not optional marketing -- it must not be suppressed by
        # the optional-email preference.
        NotificationType.SELLER_APPLICATION_SUBMITTED,
        NotificationType.SELLER_APPLICATION_APPROVED,
        NotificationType.SELLER_APPLICATION_REJECTED,
    }

    # Notification templates
    TEMPLATES = {
        NotificationType.POST_LIKE: {
            "title": "New like",
            "message": "{username} liked your post",
        },
        NotificationType.POST_COMMENT: {
            "title": "New comment",
            "message": "{username} commented on your post",
        },
        NotificationType.NEW_FOLLOWER: {
            "title": "New follower",
            "message": "{username} started following you",
        },
        NotificationType.PRODUCT_REVIEW: {
            "title": "New Review",
            "message": "{username} reviewed {product_name} with {rating} stars",
        },
        NotificationType.REVIEW_UPVOTE: {
            "title": "Review Upvoted",
            "message": "{username} found your review helpful",
        },
        NotificationType.ORDER_UPDATE: {
            "title": "Order update",
            "message": "Your order #{order_id} is {status}",
        },
        NotificationType.SHIPMENT_UPDATE: {
            "title": "Shipment update",
            "message": "Your shipment for order #{order_id} is {status}",
        },
        NotificationType.PROMOTIONAL: {
            "title": "Special offer",
            "message": "{message}",
        },
        NotificationType.SYSTEM_ALERT: {
            "title": "System notification",
            "message": "{message}",
        },
        NotificationType.FULFILMENT_REQUEST: {
            "title": "New order to fulfil",
            "message": "{message}",
        },
        NotificationType.SUBSTITUTION_APPROVAL_REQUIRED: {
            "title": "Approval needed",
            "message": "{message}",
        },
        # 10.3 -- real bug, never caught: this type had no template entry
        # at all, so a real (non-mocked) call would raise ValueError.
        # Caught while wiring Phase 12's notifications, none of which
        # exercise the real create_notification() call path in tests.
        NotificationType.THIN_VOLUME_DELIVERY_CHOICE: {
            "title": "Delivery update",
            "message": "{message}",
        },
        NotificationType.ITEM_UNFULFILLED: {
            "title": "Item couldn't be fulfilled",
            "message": "{message}",
        },
        NotificationType.ORDER_CANCELLED: {
            "title": "Order cancelled",
            "message": "Order #{order_id} has been cancelled.",
        },
        NotificationType.DELIVERY_FAILED: {
            "title": "Delivery attempt failed",
            "message": "{message}",
        },
        # The emitter writes the sentence, because the interesting part is
        # which step was reached and a template cannot say "your rider is
        # outside" and "we've found you a rider" at once.
        NotificationType.DELIVERY_STATUS_UPDATE: {
            "title": "Delivery update",
            "message": "{message}",
        },
        NotificationType.DELIVERY_PICKUP_UPDATE: {
            "title": "Rider update",
            "message": "{message}",
        },
        NotificationType.REFUND_ISSUED: {
            "title": "Refund issued",
            "message": "{message}",
        },
        # Buyer request notifications
        NotificationType.REQUEST_OFFER: {
            "title": "New offer",
            "message": "{seller_name} made an offer on your request: {request_title}",
        },
        NotificationType.NEW_REQUEST_MATCH: {
            "title": "New request in your category",
            "message": "{message}",
        },
        NotificationType.OFFER_ACCEPTED: {
            "title": "Offer accepted",
            "message": "Your offer for {request_title} was accepted!",
        },
        NotificationType.OFFER_REJECTED: {
            "title": "Offer rejected",
            "message": "Your offer for {request_title} was not selected",
        },
        NotificationType.OFFER_WITHDRAWN: {
            "title": "Offer withdrawn",
            "message": "{seller_name} withdrew their offer for {request_title}",
        },
        NotificationType.REQUEST_CLOSED: {
            "title": "Request closed",
            "message": "Your request '{request_title}' has been closed",
        },
        NotificationType.REQUEST_STATUS_CHANGE: {
            "title": "Request status update",
            "message": "Your request '{request_title}' status changed to {status}",
        },
        NotificationType.REQUEST_EXPIRED: {
            "title": "Request expired",
            "message": "Your request '{request_title}' has expired",
        },
        # Cart and order notifications
        NotificationType.CART_ITEM_ADDED: {
            "title": "Item added to cart",
            "message": "{product_name} was added to a customer's cart",
        },
        NotificationType.ORDER_PLACED: {
            "title": "New order",
            "message": "New order #{order_id} has been placed",
        },
        # Riders. Short, and leading with the money or the place, because
        # these are read on a phone mounted to a handlebar.
        NotificationType.DELIVERY_AVAILABLE: {
            "title": "New delivery nearby",
            "message": "A delivery is available near you. {pickup}",
        },
        NotificationType.DELIVERY_ASSIGNED: {
            "title": "Delivery assigned",
            "message": "You're on delivery {reference}. {pickup}",
        },
        NotificationType.DELIVERY_EARNING_CREDITED: {
            "title": "You've been paid",
            "message": "{amount} for delivery {reference} is in your wallet.",
        },
        NotificationType.PAYMENT_SUCCESS: {
            "title": "Payment successful",
            "message": "Payment for order #{order_id} was successful",
        },
        NotificationType.PAYMENT_FAILED: {
            "title": "Payment failed",
            "message": "Payment for order #{order_id} failed. Please try again.",
        },
        # Social notifications
        NotificationType.NICHE_INVITATION: {
            "title": "Community invitation",
            "message": "{inviter_name} invited you to join {niche_name}",
        },
        NotificationType.NICHE_POST_APPROVED: {
            "title": "Post approved",
            "message": "Your post in {niche_name} has been approved",
        },
        NotificationType.NICHE_POST_REJECTED: {
            "title": "Post rejected",
            "message": "Your post in {niche_name} was not approved",
        },
        NotificationType.MODERATION_ACTION: {
            "title": "Your report",
            "message": "{action_type}",
        },
        NotificationType.SELLER_APPLICATION_SUBMITTED: {
            "title": "Application received",
            "message": "{message}",
        },
        NotificationType.SELLER_APPLICATION_APPROVED: {
            "title": "You're approved to sell",
            "message": "{message}",
        },
        NotificationType.SELLER_APPLICATION_REJECTED: {
            "title": "Seller application update",
            "message": "{message}",
        },
        NotificationType.CHAT_MESSAGE: {
            "title": "New message",
            "message": "{username} sent you a message: {message}",
        },
        NotificationType.CHAT_OFFER: {
            "title": "New offer",
            "message": "{username} made an offer on {product_name}",
        },
        NotificationType.CHAT_OFFER_RESPONSE: {
            "title": "Offer update",
            "message": "{username} {response} your offer",
        },
        NotificationType.WALLET_TOPUP_COMPLETED: {
            "title": "Wallet funded",
            "message": "Your wallet was credited with {amount} {currency}",
        },
        NotificationType.WALLET_TOPUP_FAILED: {
            "title": "Wallet top-up failed",
            "message": "Your wallet top-up could not be completed. {message}",
        },
        NotificationType.WITHDRAWAL_COMPLETED: {
            "title": "Withdrawal complete",
            "message": "Your withdrawal of {amount} {currency} is complete",
        },
        NotificationType.WITHDRAWAL_FAILED: {
            "title": "Withdrawal failed",
            "message": "Your withdrawal could not be completed. {message}",
        },
        # Proactive re-engagement / reminders. The emitter writes the sentence
        # in most cases (the interesting part -- how many days, which item,
        # how much sold -- is dynamic and a fixed template can't phrase it), so
        # these mostly pass {title}/{message} through.
        NotificationType.REENGAGEMENT_INACTIVITY: {
            "title": "{title}",
            "message": "{message}",
        },
        NotificationType.ABANDONED_CART: {
            "title": "Your cart is waiting",
            "message": "{message}",
        },
        NotificationType.STREAK_AT_RISK: {
            "title": "Keep your streak alive 🔥",
            "message": "{message}",
        },
        NotificationType.SAVED_ITEM_SALE: {
            "title": "Price drop on your wishlist",
            "message": "{message}",
        },
        NotificationType.FULFILMENT_REMINDER: {
            "title": "Order still needs your response",
            "message": "{message}",
        },
        NotificationType.SELLER_WEEKLY_DIGEST: {
            "title": "Your week on Markt",
            "message": "{message}",
        },
        # Second wave.
        NotificationType.SAVED_ITEM_STOCK: {
            "title": "Wishlist item update",
            "message": "{message}",
        },
        NotificationType.REQUEST_EXPIRING_SOON: {
            "title": "Your request is expiring",
            "message": "{message}",
        },
        NotificationType.REQUEST_OFFERS_WAITING: {
            "title": "Offers waiting for you",
            "message": "{message}",
        },
        NotificationType.FOLLOWED_SELLER_NEW: {
            "title": "New from a seller you follow",
            "message": "{message}",
        },
        NotificationType.LISTING_OUT_OF_STOCK: {
            "title": "A listing sold out",
            "message": "{message}",
        },
        NotificationType.SELLER_INACTIVITY: {
            "title": "{title}",
            "message": "{message}",
        },
        NotificationType.TIER_ALMOST_THERE: {
            "title": "Almost there 🏅",
            "message": "{message}",
        },
        NotificationType.LEADERBOARD_WEEKLY_RESET: {
            "title": "Weekly leaderboard resets soon",
            "message": "{message}",
        },
    }

    # Channel configuration by notification type
    CHANNEL_CONFIG = {
        NotificationType.POST_LIKE: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.POST_COMMENT: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.NEW_FOLLOWER: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.PRODUCT_REVIEW: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.REVIEW_UPVOTE: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.ORDER_UPDATE: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        NotificationType.SHIPMENT_UPDATE: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        NotificationType.PROMOTIONAL: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": False,  # Don't spam with promotional push
            "always_email": True,
            "marketing": True,
        },
        NotificationType.SYSTEM_ALERT: {
            "channels": [DeliveryChannel.EMAIL, DeliveryChannel.PUSH],
            "immediate_websocket": False,  # System alerts via reliable channels
            "always_email": True,
            "always_push": True,
        },
        # Seller fulfilment notifications (12.1-12.2). Same "no entry ->
        # WEBSOCKET-only, so an offline seller/buyer never gets pushed" gap
        # documented below at ITEM_UNFULFILLED -- caught the same way, by
        # tracing how this reaches the phone rather than by a test. Both
        # carry a hard response countdown (SELLER_RESPONSE_TIMEOUT_MINUTES /
        # the 9.1 ASK deadline), so a missed push here directly costs the
        # seller's Reliability score or strands the buyer's order -- no
        # email, the window is too short for it to help.
        NotificationType.FULFILMENT_REQUEST: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.SUBSTITUTION_APPROVAL_REQUIRED: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        # Buyer request notifications
        NotificationType.REQUEST_OFFER: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,  # Important business notification
        },
        NotificationType.NEW_REQUEST_MATCH: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": False,  # High-volume for an active seller; push is enough
        },
        NotificationType.OFFER_ACCEPTED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,  # Critical business notification
        },
        NotificationType.OFFER_REJECTED: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.OFFER_WITHDRAWN: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.REQUEST_CLOSED: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.REQUEST_STATUS_CHANGE: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.REQUEST_EXPIRED: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        # Cart and order notifications
        NotificationType.CART_ITEM_ADDED: {
            "channels": [DeliveryChannel.WEBSOCKET],  # Seller notification only
            "immediate_websocket": True,
            "push_when_offline": False,
        },
        # A rider who misses "a delivery is available" has lost the job to
        # someone else, so it pushes whether or not the app is open -- the
        # only type here that does. The other two are records, not summons.
        NotificationType.DELIVERY_AVAILABLE: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "always_push": True,
        },
        NotificationType.DELIVERY_ASSIGNED: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.DELIVERY_EARNING_CREDITED: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.ORDER_PLACED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,  # Critical business notification
        },
        NotificationType.PAYMENT_SUCCESS: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,  # Critical business notification
        },
        NotificationType.PAYMENT_FAILED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,  # Critical business notification
        },
        # Phase 12 (15) -- same "critical business notification" treatment
        # as payment/order events above. Without an explicit entry here,
        # NotificationService.create_notification defaults a type to
        # WEBSOCKET-only (see config_channels' own fallback) -- meaning a
        # buyer not actively connected at that exact moment (the normal
        # case for e.g. "a rider reported your delivery failed") would
        # never be pushed at all. A real gap, caught by asking "how does
        # this reach the mobile app" rather than by any test -- none of
        # this phase's tests exercise CHANNEL_CONFIG, only that
        # create_notification was called.
        NotificationType.ITEM_UNFULFILLED: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.ORDER_CANCELLED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        NotificationType.DELIVERY_FAILED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        NotificationType.REFUND_ISSUED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,  # Money moved -- buyer should always know
        },
        # 10.3: informational/actionable in-app prompt, not a critical
        # financial event -- push so it's not missed, no email.
        NotificationType.THIN_VOLUME_DELIVERY_CHOICE: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        # Social notifications
        NotificationType.NICHE_INVITATION: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.NICHE_POST_APPROVED: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.NICHE_POST_REJECTED: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.MODERATION_ACTION: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,  # Important moderation notification
        },
        # Seller application decisions are business-critical and infrequent, so
        # they get push-when-offline and email -- an approval or rejection the
        # applicant is waiting on must not sit WebSocket-only behind a closed
        # app (see the ITEM_UNFULFILLED note above on the default fallback).
        NotificationType.SELLER_APPLICATION_SUBMITTED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        NotificationType.SELLER_APPLICATION_APPROVED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        NotificationType.SELLER_APPLICATION_REJECTED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        NotificationType.CHAT_MESSAGE: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.CHAT_OFFER: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.CHAT_OFFER_RESPONSE: {
            "channels": [DeliveryChannel.WEBSOCKET, DeliveryChannel.PUSH],
            "immediate_websocket": True,
            "push_when_offline": True,
        },
        NotificationType.WALLET_TOPUP_COMPLETED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        NotificationType.WALLET_TOPUP_FAILED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        NotificationType.WITHDRAWAL_COMPLETED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        NotificationType.WITHDRAWAL_FAILED: {
            "channels": [
                DeliveryChannel.WEBSOCKET,
                DeliveryChannel.PUSH,
                DeliveryChannel.EMAIL,
            ],
            "immediate_websocket": True,
            "push_when_offline": True,
            "always_email": True,
        },
        # Re-engagement reminders. These target users who are, by definition,
        # NOT connected -- so the live WebSocket is pointless and push is the
        # whole point. always_push (not push_when_offline) because with
        # immediate_websocket False no WebSocket is attempted, and
        # push_when_offline keys off "websocket not delivered"; always_push is
        # unconditional. An explicit entry is mandatory: a missing one defaults
        # to WebSocket-only (the ITEM_UNFULFILLED trap), which for these would
        # mean nothing is ever sent.
        NotificationType.REENGAGEMENT_INACTIVITY: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.ABANDONED_CART: {
            "channels": [DeliveryChannel.PUSH, DeliveryChannel.EMAIL],
            "immediate_websocket": False,
            "always_push": True,
            "always_email": False,  # push first; the 24h nudge opts into email
        },
        NotificationType.STREAK_AT_RISK: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.SAVED_ITEM_SALE: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.FULFILMENT_REMINDER: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.SELLER_WEEKLY_DIGEST: {
            "channels": [DeliveryChannel.PUSH, DeliveryChannel.EMAIL],
            "immediate_websocket": False,
            "always_push": True,
            "always_email": True,
        },
        # Second wave -- all push-only reminders, same offline-targeting policy.
        NotificationType.SAVED_ITEM_STOCK: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.REQUEST_EXPIRING_SOON: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.REQUEST_OFFERS_WAITING: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.FOLLOWED_SELLER_NEW: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.LISTING_OUT_OF_STOCK: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.SELLER_INACTIVITY: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.TIER_ALMOST_THERE: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
        NotificationType.LEADERBOARD_WEEKLY_RESET: {
            "channels": [DeliveryChannel.PUSH],
            "immediate_websocket": False,
            "always_push": True,
        },
    }

    @staticmethod
    def _owner_filter(owner_id: str) -> Dict[str, str]:
        """Which column this id belongs in.

        Every method here takes one `user_id` that is really "whoever this is
        for" -- a buyer or seller (`USR_`, the `User` table) or a rider
        (`DEL_`, the structurally separate `DeliveryUser` table). The two id
        formats never collide, so the prefix routes the write without a
        second parameter at every call site. Same approach, deliberately, as
        WalletService._owner_filter.
        """
        if str(owner_id).startswith("DEL_"):
            return {"delivery_user_id": owner_id}
        return {"user_id": owner_id}

    @staticmethod
    def is_rider(owner_id: str) -> bool:
        return str(owner_id).startswith("DEL_")

    @staticmethod
    def is_transactional_email(notification_type: NotificationType) -> bool:
        return notification_type in NotificationService.TRANSACTIONAL_EMAIL_TYPES

    @staticmethod
    def create_notification(
        user_id: str,
        notification_type: NotificationType,
        actor_id: Optional[str] = None,
        reference_type: Optional[str] = None,
        reference_id: Optional[str] = None,
        metadata_: Optional[Dict[str, Any]] = None,
    ) -> Optional[Notification]:
        """Create notification with intelligent delivery strategy"""
        try:
            template = NotificationService.TEMPLATES.get(notification_type)
            if not template:
                raise ValueError(
                    f"No template for notification type {notification_type}"
                )

            # Get actor info if needed
            actor_name = None
            if actor_id:
                from app.users.models import User

                with session_scope() as session:
                    actor = session.query(User).get(actor_id)
                    if actor:
                        actor_name = actor.username

            # Format message with safe defaults
            format_data = {
                "username": actor_name or "Someone",
                "product_name": (
                    metadata_.get("product_name", "your product")
                    if metadata_
                    else "your product"
                ),
                "rating": metadata_.get("rating", 0) if metadata_ else 0,
                # The order *number* where the emitter carries one. The
                # reference_id is an ORD_ id, which is what the buyer used to
                # be shown -- in the notification list and, since the message
                # is the push body, on their lock screen.
                "order_id": (
                    (metadata_ or {}).get("order_number") or reference_id or "N/A"
                ),
                "status": _human_status(
                    (metadata_ or {}).get("status", "updated") or "updated"
                ),
                "message": metadata_.get("message", "") if metadata_ else "",
                # Emitter-supplied title, for types whose title varies at send
                # time (e.g. the tiered REENGAGEMENT_INACTIVITY copy). Templates
                # with a static title ignore this -- they contain no {title}.
                "title": metadata_.get("title", "") if metadata_ else "",
                # Buyer request variables
                "seller_name": (
                    metadata_.get("seller_name", "A seller")
                    if metadata_
                    else "A seller"
                ),
                "request_title": (
                    metadata_.get("request_title", "your request")
                    if metadata_
                    else "your request"
                ),
                # Social variables
                "inviter_name": (
                    metadata_.get("inviter_name", "Someone") if metadata_ else "Someone"
                ),
                "niche_name": (
                    metadata_.get("niche_name", "a community")
                    if metadata_
                    else "a community"
                ),
                "action_type": (
                    metadata_.get("action_type", "moderation")
                    if metadata_
                    else "moderation"
                ),
                # Rider templates.
                "pickup": (metadata_ or {}).get("pickup", ""),
                "reference": (metadata_ or {}).get("reference", ""),
                # Blank rather than 0: "credited with 0" is a number someone
                # will act on, and a missing amount is a bug in the emitter,
                # not a zero-value credit.
                "amount": (metadata_ or {}).get("amount", ""),
                "currency": (metadata_ or {}).get("currency", "NGN"),
                "response": (metadata_ or {}).get("response", "updated"),
            }

            # A placeholder with nothing behind it used to raise KeyError
            # here, and every caller swallows that -- so one template gaining
            # a field the callers do not pass made its notifications vanish
            # rather than read oddly. An empty string is the better failure.
            message = template["message"].format_map(_Blanks(format_data)).strip()
            # Titles are static for almost every type (no placeholders, so
            # formatting is a no-op), but a few re-engagement types carry a
            # {title} the emitter fills per send. Fall back to "Markt" if an
            # emitter-driven title resolves empty, so a push is never titleless.
            title = (
                template["title"].format_map(_Blanks(format_data)).strip() or "Markt"
            )

            with session_scope() as session:
                notification = Notification(
                    **NotificationService._owner_filter(user_id),
                    type=notification_type,
                    title=title,
                    message=message,
                    is_read=False,
                    is_seen=False,
                    reference_type=reference_type,
                    reference_id=reference_id,
                    # Through json_safe: metadata_ is JSONB and callers pass
                    # money straight in (payment amounts, order totals).
                    # Decimal does not serialise, and the failure lands at
                    # flush -- which, for a notification created inside a
                    # payment's own transaction, took the payment's other
                    # work down with it.
                    metadata_=json_safe(metadata_ or {}),
                )
                session.add(notification)
                session.flush()

                notification_data = notification.to_dict()

                # Hybrid delivery strategy
                delivery_config = NotificationService.CHANNEL_CONFIG.get(
                    notification_type, {}
                )

                # 1. Immediate WebSocket delivery if user is online
                websocket_delivered = False
                if delivery_config.get("immediate_websocket", True):
                    websocket_delivered = (
                        NotificationService._try_immediate_websocket_delivery(
                            user_id, notification_data
                        )
                    )

                # 2. Queue remaining channels for async delivery
                remaining_channels = []
                config_channels = delivery_config.get(
                    "channels", [DeliveryChannel.WEBSOCKET]
                )

                for channel in config_channels:
                    if channel == DeliveryChannel.WEBSOCKET and websocket_delivered:
                        continue  # Already delivered via WebSocket
                    elif channel == DeliveryChannel.PUSH:
                        # Send push if offline OR if always_push is True
                        if (
                            not websocket_delivered
                            and delivery_config.get("push_when_offline", True)
                        ) or delivery_config.get("always_push", False):
                            remaining_channels.append(channel)
                    elif channel == DeliveryChannel.EMAIL:
                        # Send email if always_email is True
                        if delivery_config.get("always_email", False):
                            remaining_channels.append(channel)

                # Queue for async delivery
                if remaining_channels:
                    from .tasks import deliver_notification

                    channel_values = [channel.value for channel in remaining_channels]
                    deliver_notification.delay(notification_data, channel_values)

                logger.info(
                    f"Notification created for user {user_id}, websocket_delivered={websocket_delivered}"
                )
                return notification

        except Exception as e:
            logger.error(f"Notification creation failed: {str(e)}")
            raise

    @staticmethod
    def _try_immediate_websocket_delivery(
        user_id: str, notification_data: Dict
    ) -> bool:
        """Attempt immediate WebSocket delivery, return True if successful"""
        try:
            # Check if user has active connections using centralized manager
            from main.sockets import SocketManager

            if not SocketManager.is_user_online(user_id):
                return False

            # Use centralized emission methods
            from main.sockets import emit_to_user

            # Emit notification
            success = emit_to_user(
                user_id, "notification", notification_data, namespace="/notifications"
            )

            if success:
                # Update unread count in real-time
                unread_count = NotificationService.get_unread_count(user_id)
                emit_to_user(
                    user_id,
                    "unread_count_update",
                    {"count": unread_count},
                    namespace="/notifications",
                )

                logger.info(
                    f"Immediate WebSocket delivery successful for user {user_id}"
                )
                return True

            return False

        except Exception as e:
            logger.error(
                f"Immediate WebSocket delivery failed for user {user_id}: {str(e)}"
            )
            return False

    @staticmethod
    def get_user_notifications(
        user_id: str, page: int = 1, per_page: int = 20, unread_only: bool = False
    ) -> Dict:
        """Get paginated notifications for user"""
        try:
            with session_scope() as session:
                query = session.query(Notification).filter(
                    getattr(Notification, _owner_column(user_id)) == user_id
                )

                if unread_only:
                    query = query.filter(Notification.is_read == False)

                query = query.order_by(Notification.created_at.desc())

                paginator = Paginator(query, page=page, per_page=per_page)
                result = paginator.paginate({})

                # Mark notifications as seen (appeared in UI)
                if not unread_only:
                    NotificationService._mark_as_seen(
                        session, user_id, [item.id for item in result["items"]]
                    )

                return {
                    "items": [item.to_dict() for item in result["items"]],
                    "pagination": {
                        "page": result["page"],
                        "per_page": result["per_page"],
                        "total_items": result["total_items"],
                        "total_pages": result["total_pages"],
                    },
                }
        except SQLAlchemyError as e:
            logger.error(f"Error fetching notifications: {str(e)}")
            raise NotFoundError("Failed to fetch notifications")

    @staticmethod
    def mark_as_read(user_id: str, notification_ids: Optional[List[int]] = None) -> int:
        """Mark notifications as read"""
        try:
            with session_scope() as session:
                query = session.query(Notification).filter(
                    getattr(Notification, _owner_column(user_id)) == user_id,
                    Notification.is_read == False,
                )

                if notification_ids:
                    query = query.filter(Notification.id.in_(notification_ids))

                updated = query.update({"is_read": True}, synchronize_session=False)
                session.commit()

                # Emit real-time unread count update using centralized method
                if updated > 0:
                    from main.sockets import emit_to_user

                    unread_count = NotificationService.get_unread_count(user_id)
                    emit_to_user(
                        user_id,
                        "unread_count_update",
                        {"count": unread_count},
                        namespace="/notifications",
                    )

                return updated

        except SQLAlchemyError as e:
            logger.error(f"Error marking notifications as read: {str(e)}")
            raise

    @staticmethod
    def get_unread_count(user_id: str) -> int:
        """Get count of unread notifications"""
        try:
            with session_scope() as session:
                return (
                    session.query(Notification)
                    .filter(
                        getattr(Notification, _owner_column(user_id)) == user_id,
                        Notification.is_read == False,
                    )
                    .count()
                )
        except SQLAlchemyError as e:
            logger.error(f"Error getting unread count: {str(e)}")
            return 0

    @staticmethod
    def _mark_as_seen(session, user_id: str, notification_ids: List[int]):
        """Mark notifications as seen (internal helper)"""
        try:
            session.query(Notification).filter(
                getattr(Notification, _owner_column(user_id)) == user_id,
                Notification.id.in_(notification_ids),
                Notification.is_seen == False,
            ).update({"is_seen": True}, synchronize_session=False)
        except Exception as e:
            logger.error(f"Error marking notifications as seen: {str(e)}")


class PushService:
    """Remote push notifications via the Expo Push API.

    Tokens are Expo push tokens (``ExponentPushToken[...]``) registered by the
    mobile client. Sending is best-effort; invalid tokens returned by Expo
    (``DeviceNotRegistered``) are pruned so we stop pushing to dead devices.
    """

    EXPO_PUSH_URL = "https://exp.host/--/api/v2/push/send"

    @staticmethod
    def register_token(user_id: str, token: str, platform: str = None) -> None:
        from .models import PushToken

        if not token:
            return
        with session_scope() as session:
            owner = NotificationService._owner_filter(user_id)
            existing = session.query(PushToken).filter_by(token=token).first()
            if existing:
                # A device can change hands between a rider and a shopper
                # account; clear the other column rather than leaving both set
                # and tripping the single-owner constraint.
                existing.user_id = owner.get("user_id")
                existing.delivery_user_id = owner.get("delivery_user_id")
                if platform:
                    existing.platform = platform
            else:
                session.add(PushToken(token=token, platform=platform, **owner))

    @staticmethod
    def remove_token(token: str) -> None:
        from .models import PushToken

        with session_scope() as session:
            session.query(PushToken).filter_by(token=token).delete()

    @staticmethod
    def get_user_tokens(user_id: str) -> List[str]:
        from .models import PushToken

        with session_scope() as session:
            return [
                t.token
                for t in (
                    session.query(PushToken)
                    .filter_by(**NotificationService._owner_filter(user_id))
                    .all()
                )
            ]

    @staticmethod
    def send_to_user(
        user_id: str, title: str, body: str, data: Dict[str, Any] = None
    ) -> None:
        tokens = PushService.get_user_tokens(user_id)
        if tokens:
            PushService.send_to_tokens(tokens, title, body, data)

    @staticmethod
    def send_to_tokens(
        tokens: List[str], title: str, body: str, data: Dict[str, Any] = None
    ) -> None:
        import requests

        messages = [
            {
                "to": t,
                "title": title,
                "body": body,
                "data": data or {},
                "sound": "default",
                "channelId": "default",
            }
            for t in tokens
            if str(t).startswith("ExponentPushToken")
        ]
        if not messages:
            return
        try:
            resp = requests.post(
                PushService.EXPO_PUSH_URL,
                json=messages,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                timeout=10,
            )
            PushService._prune_invalid(resp, messages)
        except Exception as e:
            logger.error(f"Expo push send failed: {e}")

    @staticmethod
    def _prune_invalid(resp, messages) -> None:
        """Remove tokens Expo reports as no longer registered."""
        try:
            tickets = (resp.json() or {}).get("data", [])
        except Exception:
            return
        for msg, ticket in zip(messages, tickets):
            if (
                isinstance(ticket, dict)
                and ticket.get("status") == "error"
                and (ticket.get("details") or {}).get("error") == "DeviceNotRegistered"
            ):
                PushService.remove_token(msg["to"])
