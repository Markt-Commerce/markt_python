# python imports
import logging
import requests
import hashlib
import hmac
from datetime import datetime
from typing import Any, Dict, Optional

# package imports
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

# project imports
from external.redis import redis_client
from app.libs.session import session_scope, read_scope
from decimal import Decimal

from app.libs.money import to_money, to_subunit, from_subunit, json_safe
from app.libs.errors import (
    NotFoundError,
    ValidationError,
    ConflictError,
    APIError,
    ForbiddenError,
)

# app imports
from .mode import handover_mode
from .models import Payment, Transaction, PaymentStatus, PaymentMethod
from app.orders.models import Order, OrderStatus, OrderItem
from app.orders.fees import build_fee_breakdown
from app.users.models import User, Seller, Buyer
from app.cart.models import Cart
from app.notifications.services import NotificationService
from app.notifications.models import NotificationType

logger = logging.getLogger(__name__)


def to_subunit(amount: float) -> int:
    """Naira -> kobo, the subunit Paystack expects for every amount field.

    Rounds rather than truncates: amounts are carried as floats, and
    int(1234.56 * 100) is 123455, not 123456, because 1234.56 has no exact
    binary representation. That silently undercharged by a kobo on a large
    share of real prices.
    """
    return int(round(amount * 100))


class PaymentService:
    """Payment service with Paystack integration for Nigeria"""

    # Paystack configuration
    PAYSTACK_BASE_URL = "https://api.paystack.co"
    PAYSTACK_SECRET_KEY = None  # Set from config
    PAYSTACK_PUBLIC_KEY = None  # Set from config

    # Cache configuration
    CACHE_EXPIRY = 1800  # 30 minutes
    PAYMENT_CACHE_KEY = "payment:{payment_id}"

    @classmethod
    def initialize_paystack(cls, secret_key: str, public_key: str):
        """Initialize Paystack configuration"""
        cls.PAYSTACK_SECRET_KEY = secret_key
        cls.PAYSTACK_PUBLIC_KEY = public_key
        logger.info("Paystack payment service initialized")

    @staticmethod
    def _resolve_order_payment_amount(
        order: Order, client_amount: Optional[float]
    ) -> Decimal:
        """Derive the payable amount from the order; optionally validate client input.

        Both sides go through to_money before they meet. order.total is Decimal
        (NUMERIC(12,2)) while client_amount arrives from JSON as a float, and
        subtracting one from the other raises:

            unsupported operand type(s) for -: 'float' and 'decimal.Decimal'

        which surfaced to the buyer as "Failed to initialize payment" -- every
        card payment, blocked. Returns Decimal because that is what
        Payment.amount stores and what WalletService.pay_for_order expects.
        """
        expected = to_money(order.total if order.total is not None else order.subtotal)
        if expected is None:
            raise ValidationError("Order total is not set")
        if client_amount is not None:
            supplied = to_money(client_amount)
            # A cent of tolerance, as before -- clients round.
            if supplied is None or abs(supplied - expected) > Decimal("0.01"):
                raise ValidationError(
                    f"Payment amount {client_amount} does not match order total {expected}"
                )
        return expected

    @staticmethod
    def complete_payment(
        *,
        payment_id: Optional[str] = None,
        reference: Optional[str] = None,
        gateway_response: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Idempotently mark a payment completed and advance the order lifecycle."""
        if not payment_id and not reference:
            return False

        with session_scope() as session:
            # Row-lock the payment: Paystack's charge.success webhook and the
            # browser callback's verify both land here within the same second.
            # Without the lock both read status=PENDING, both reduce inventory,
            # and the loser can blow up with "Insufficient stock" — turning a
            # gateway-confirmed success into a failed redirect for the user.
            # (No joinedload here: FOR UPDATE can't be combined with the outer
            # joins eager loading generates; relations lazy-load fine below.)
            query = session.query(Payment).with_for_update()
            if payment_id:
                payment = query.filter_by(id=payment_id).first()
            else:
                payment = query.filter_by(transaction_id=reference).first()

            if not payment:
                logger.warning(
                    "complete_payment: payment not found (id=%s, ref=%s)",
                    payment_id,
                    reference,
                )
                return False

            already_completed = payment.status == PaymentStatus.COMPLETED

            if not already_completed:
                payment.transition_to(PaymentStatus.COMPLETED)
                payment.paid_at = datetime.utcnow()
                if gateway_response is not None:
                    payment.gateway_response = gateway_response

            order = payment.order
            if order and order.status in (
                OrderStatus.PENDING,
                OrderStatus.PENDING_PAYMENT,
            ):
                order.status = OrderStatus.READY_FOR_DELIVERY
                if not order.order_number:
                    order.order_number = order.generate_order_number()

                for item in order.items:
                    if item.status == OrderItem.Status.PENDING:
                        item.status = OrderItem.Status.PROCESSING

                if not already_completed:
                    from app.products.services import ProductService

                    ProductService.reduce_inventory_for_order(order.items)

                    existing_txn = (
                        session.query(Transaction)
                        .filter_by(reference=f"PAY_{payment.id}")
                        .first()
                    )
                    if not existing_txn:
                        transaction = Transaction(
                            user_id=order.buyer.user_id,
                            seller_id=order.items[0].seller_id if order.items else None,
                            amount=payment.amount,
                            type="debit",
                            reference=f"PAY_{payment.id}",
                            status="completed",
                            payment_metadata=gateway_response or {},
                        )
                        session.add(transaction)

            if not already_completed and order:
                # Paying is what empties the basket, not checking out.
                #
                # Only the items that were actually bought: a buyer who added
                # something else while this order sat unpaid should still find
                # it there afterwards. And only when the payment completes
                # *here* -- a duplicate or late webhook must not reach in and
                # clear a basket the buyer has since refilled.
                PaymentService._clear_purchased_items_from_cart(session, order)

                # The same moment, for the same reason. A chat offer is spent
                # by buying, not by reaching the payment screen -- so a buyer
                # who backs out to change a quantity still has theirs.
                PaymentService._spend_chat_discount(session, order)

            session.flush()

            # Inside the transaction: a delivery that thinks it is unpaid, for
            # an order that is paid, is a bookkeeping lie.
            from app.delivery_pricing.dispatch import mark_paid

            delivery = (
                mark_paid(session, payment.order_id) if payment.order_id else None
            )
            needs_dispatch = delivery is not None

            if not already_completed:
                PaymentService._send_payment_notifications(
                    payment, PaymentStatus.COMPLETED
                )
                PaymentService._emit_payment_confirmed(payment)

            PaymentService._invalidate_payment_cache(payment.id)
            order_id_for_dispatch = payment.order_id

            # Who has to agree to fulfil what. Gathered here because these
            # outlive the session, and only on the transition -- a retried
            # webhook must not reopen a window that has already been
            # answered.
            item_specs = (
                [
                    (item.id, item.seller_id, item.quantity, item.product_id)
                    for item in order.items
                    if item.seller_id
                ]
                if order and not already_completed
                else []
            )

        # Outside it: creating the courier job calls another company over the
        # network. It must not be able to roll back a payment that already
        # succeeded, nor leave a real job against an order that did not commit.
        if needs_dispatch:
            PaymentService._dispatch_delivery(order_id_for_dispatch)

        PaymentService._open_seller_windows(item_specs)
        return True

    @staticmethod
    def _open_seller_windows(item_specs) -> None:
        """Open the seller-acceptance window for each item of a paid order.

        The payment-first checkout has always done this
        (complete_checkout_payment, below). The cart checkout never did,
        and the consequence was invisible until batching: an order with
        no FulfilmentAllocation is not "fully routed and confirmed", so
        DeliveryRunService._order_is_ready refuses it and it can never
        join a delivery run. Every order placed through the app's own
        basket was in that state -- paid, deliverable as a single order,
        and permanently ineligible for the batched runs the whole 10.x
        design is built around.

        Relaxing the run's check was the other option and the wrong one:
        READY_FOR_DELIVERY only means the money arrived, so an order
        without an allocation is one no seller has agreed to fulfil, and
        putting that on a rider's route is how a run reaches a shop that
        is not expecting it.

        Outside the payment transaction, and each item independently:
        the money is in and the order exists either way.
        """
        if not item_specs:
            return

        from app.fulfilment.services import FulfilmentService

        for order_item_id, seller_id, quantity, product_id in item_specs:
            try:
                FulfilmentService.create_allocation(
                    order_item_id, seller_id, quantity, product_id=product_id
                )
            except ConflictError:
                # Already open. Paystack retries anything that is not a
                # 2xx and re-sends on its own besides, so arriving at an
                # item whose window is already open is success.
                logger.info(
                    "Fulfilment for order item %s was already open; "
                    "ignoring the duplicate",
                    order_item_id,
                )
            except Exception:
                logger.exception(
                    "Could not open the seller window for order item %s",
                    order_item_id,
                )

    @staticmethod
    def complete_checkout_payment(
        *,
        payment_id: Optional[str] = None,
        reference: Optional[str] = None,
        gateway_response: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Completion path for payment-first checkouts (see
        initialize_checkout_payment): mark the payment COMPLETED and, if
        the order hasn't been built yet, build it from the stored snapshot
        and confirm the reservations into it.

        Deliberately a separate function from complete_payment rather than
        a branch inside it: complete_payment assumes payment.order already
        exists at every step (status updates, inventory reduction,
        notifications), and this flow has no order until this function
        creates one.

        Idempotency is anchored on payment.order_id, not payment.status --
        the webhook and the browser-callback verification path can both
        reach this (see verify_payment), and only order_id reliably answers
        "has the order already been built," since payment.status flips to
        COMPLETED in the same call that's trying to answer that question.
        """
        if not payment_id and not reference:
            return False

        with session_scope() as session:
            query = session.query(Payment).with_for_update()
            if payment_id:
                payment = query.filter_by(id=payment_id).first()
            else:
                payment = query.filter_by(transaction_id=reference).first()

            if not payment:
                logger.warning(
                    "complete_checkout_payment: payment not found (id=%s, ref=%s)",
                    payment_id,
                    reference,
                )
                return False

            if payment.status != PaymentStatus.COMPLETED:
                payment.transition_to(PaymentStatus.COMPLETED)
                payment.paid_at = datetime.utcnow()
                if gateway_response is not None:
                    payment.gateway_response = gateway_response
                session.flush()

            if payment.order_id:
                # Already built -- the other completion path (webhook vs.
                # browser callback) already won this race.
                PaymentService._invalidate_payment_cache(payment.id)
                return True

            snapshot = payment.pending_checkout_data
            if not snapshot:
                logger.error(
                    "complete_checkout_payment: payment %s has no checkout "
                    "snapshot to build an order from",
                    payment.id,
                )
                PaymentService._invalidate_payment_cache(payment.id)
                return True

            from app.orders.services import OrderService
            from app.inventory.services import InventoryService

            order = OrderService.create_order_from_checkout_snapshot(
                session, snapshot, payment.buyer_id
            )
            payment.order_id = order.id

            PaymentService._attach_paid_delivery(session, order, snapshot)
            # This flow only reaches here once the money is in, so the
            # delivery is paid the moment it is attached. Through the same
            # transition as every other path rather than being written
            # straight to PAID, so the state machine stays the only authority
            # on what is legal.
            from app.delivery_pricing.dispatch import mark_paid

            mark_paid(session, order.id)

            failed_reservation_ids = set(
                InventoryService.confirm_reservations(
                    session,
                    [
                        item["reservation_id"]
                        for item in snapshot["items"]
                        if item.get("reservation_id")
                    ],
                    order.id,
                )
            )

            # 14.3 payment/escrow reconciliation: Payment.FAILED->COMPLETED
            # is deliberately allowed for a late-webhook rescue (see
            # Payment's own transition-graph comment) -- but by the time
            # that rescue lands, this specific item's reservation may have
            # already expired and its stock gone to someone else.
            # confirm_reservations reports exactly which ones -- those
            # items must NOT get a seller-acceptance window opened for
            # stock we no longer actually hold; refund just that item
            # instead (reuses the same primitive 9.1's ASK timeout does).
            unsecured_order_item_ids = [
                order_item.id
                for order_item, snapshot_item in zip(order.items, snapshot["items"])
                if snapshot_item.get("reservation_id") in failed_reservation_ids
            ]

            # Through the same resolver the read path uses. These two used to
            # disagree -- this one had no expiry filter and no ordering, the
            # read had both -- so with more than one cart row per buyer this
            # could clear a different cart than the app was displaying, and the
            # paid-for item stayed in the basket.
            from app.cart.services import CartService

            cart = CartService.resolve_cart(session, payment.buyer_id)
            if cart:
                from app.cart.models import CartItem

                session.query(CartItem).filter_by(cart_id=cart.id).delete()
                # The bulk delete bypasses the ORM, so nothing invalidates the
                # cached copy on its own.
                CartService._invalidate_cart_cache(cart.buyer_id)

            session.flush()
            payment_id_for_cache = payment.id
            payment_order_id = order.id
            item_specs = [
                (item.id, item.seller_id, item.quantity, item.product_id)
                for item in order.items
                if item.id not in unsecured_order_item_ids
            ]

        PaymentService._dispatch_delivery(payment_order_id)

        # Open the seller-acceptance window (12.1-12.2, Phase 5) only
        # after the order has actually committed -- an allocation (and its
        # seller notification) must never be created for an order that
        # turned out not to persist.
        from app.fulfilment.services import FulfilmentService

        for order_item_id, seller_id, quantity, product_id in item_specs:
            try:
                FulfilmentService.create_allocation(
                    order_item_id, seller_id, quantity, product_id=product_id
                )
            except ConflictError:
                # Already allocated. A retried charge.success is normal
                # traffic -- Paystack retries anything that is not a 2xx, and
                # it re-sends on its own besides -- so arriving at an item
                # that already has its seller window open is success, not
                # failure.
                logger.info(
                    "Fulfilment for order item %s was already open; "
                    "ignoring the duplicate",
                    order_item_id,
                )
            except Exception:
                # The money is in and the order exists. Opening the seller's
                # acceptance window is the next step, not part of the
                # payment, and letting it escape turned a completed payment
                # into a non-2xx that makes Paystack retry something that
                # will never succeed.
                logger.exception(
                    "Could not open fulfilment for order item %s -- the "
                    "order stands and needs a human",
                    order_item_id,
                )

        if unsecured_order_item_ids:
            logger.warning(
                "complete_checkout_payment: reservation(s) lapsed before "
                "payment %s completed -- refunding unsecured item(s) %s "
                "instead of opening fulfilment for them",
                payment_id_for_cache,
                unsecured_order_item_ids,
            )
            for order_item_id in unsecured_order_item_ids:
                OrderService.refund_unresolved_item(
                    order_item_id,
                    reason=("Stock reservation expired before payment completed"),
                )

        PaymentService._invalidate_payment_cache(payment_id_for_cache)
        return True

    @staticmethod
    def _spend_chat_discount(session, order) -> None:
        """Burn the chat offer this order was priced with, once, on payment.

        Guarded by `already_completed` at the call site, so a duplicate or
        late webhook cannot spend it twice for one order.

        Never raises. The money has already moved; an offer that could not be
        marked used is a bookkeeping problem to chase, not a reason to fail a
        payment that went through.
        """
        discount_id = getattr(order, "chat_discount_id", None)
        if not discount_id:
            return
        try:
            from app.chats.models import ChatDiscount
            from app.chats.services import DiscountService

            discount = (
                session.query(ChatDiscount)
                .filter(ChatDiscount.id == discount_id)
                .with_for_update()
                .first()
            )
            if discount is None:
                return
            if discount.usage_count >= (discount.usage_limit or 1):
                # Two unpaid orders can carry the same single-use offer -- the
                # buyer went back, checked out again, and paid both. The
                # second one is already priced and paid, so there is nothing
                # to take back; it is recorded rather than silently ignored.
                logger.warning(
                    "Chat discount %s was already spent when order %s paid",
                    discount_id,
                    order.id,
                )
                return
            DiscountService.consume(session, discount)
        except Exception:
            logger.exception(
                "Could not spend chat discount %s for order %s", discount_id, order.id
            )

    @staticmethod
    def _clear_purchased_items_from_cart(session, order) -> None:
        """Take the things that were just paid for out of the buyer's cart.

        Matched on product and variant rather than wiping the cart, because
        the cart is now kept alive through checkout: anything added while the
        order sat unpaid is still wanted and must survive.

        Best effort. A cart that could not be tidied is a cosmetic problem;
        raising here would fail a payment that has already gone through.
        """
        try:
            from app.cart.models import CartItem
            from app.cart.services import CartService

            buyer = getattr(order, "buyer", None)
            user_id = getattr(buyer, "user_id", None)
            if not user_id:
                return

            cart = CartService.resolve_cart(session, order.buyer_id)
            if cart is None:
                return

            purchased = {(i.product_id, i.variant_id) for i in order.items}
            if not purchased:
                return

            removed = 0
            for item in list(cart.items):
                if (item.product_id, item.variant_id) in purchased:
                    session.delete(item)
                    removed += 1

            if removed:
                # The ORM deletes above bypass nothing, but the cached copy
                # still has to be dropped or the app shows the old basket.
                CartService._invalidate_cart_cache(cart.buyer_id)
                logger.info(
                    "Cleared %s paid item(s) from the cart for order %s",
                    removed,
                    order.id,
                )
        except Exception:
            logger.exception(
                "Could not tidy the cart after order %s was paid", order.id
            )

    @staticmethod
    def return_to_buyer(order_id: str, amount_minor: int, reason: str) -> str:
        """Send money owed back where this buyer asked it to go.

        Returns "wallet", "card", or "" if nothing went anywhere. Never
        raises: money owed back is an operational problem to chase, not a
        reason to fail the run settlement that discovered it.

        ADR-002 rejected crediting a wallet *instead of* refunding, and that
        still stands -- what it allowed was the buyer choosing, with the cash
        refund as the default. This reads that choice; it never makes it.

        A wallet credit that fails falls through to the card. The buyer is
        owed the money either way, and their preference is about which is
        nicer, not about whether they get paid.
        """
        if amount_minor <= 0:
            return ""

        from app.users.models import Buyer, RefundPreference

        user_id = None
        # In handover mode a wallet credit would mean Markt holding the buyer's
        # money, so refunds always go back to the source card regardless of the
        # stored preference. In escrow mode the buyer's preference still wins.
        if not handover_mode():
            try:
                with read_scope() as session:
                    row = (
                        session.query(Buyer.user_id, Buyer.refund_preference)
                        .join(Order, Order.buyer_id == Buyer.id)
                        .filter(Order.id == order_id)
                        .first()
                    )
                if row and row[1] == RefundPreference.WALLET.value:
                    user_id = row[0]
            except Exception:
                # Unreadable preference means the default, which is the card.
                logger.exception("Could not read refund preference for %s", order_id)

        if user_id:
            try:
                from app.wallet.models import WalletReferenceType
                from app.wallet.services import WalletService

                WalletService.credit(
                    user_id,
                    from_subunit(amount_minor),
                    # The existing ORDER_REFUND rather than a new label: the
                    # column is a native Postgres enum, and adding a value to
                    # one needs ownership of the type. The description
                    # carries the detail a new label would have.
                    WalletReferenceType.ORDER_REFUND,
                    order_id,
                    description=reason,
                    # Settlement can be retried; the buyer must not be paid
                    # twice for the same run.
                    idempotency_key=f"delivery-saving:{order_id}",
                )
                return "wallet"
            except Exception:
                logger.exception(
                    "Wallet credit failed for order %s; falling back to the card",
                    order_id,
                )

        return (
            "card"
            if PaymentService.refund_to_source(order_id, amount_minor, reason)
            else ""
        )

    @staticmethod
    def refund_to_source(order_id: str, amount_minor: int, reason: str) -> bool:
        """Send money back to the card it came from.

        Used when a shared delivery run settles for less than the buyer was
        charged. ADR-002 rules out crediting a wallet for this: the buyer
        paid with a card and is owed money, not store credit, and turning one
        into the other without asking is a decision Markt does not get to
        make on their behalf.

        Returns True when Paystack accepted the refund. Never raises -- a
        refund that could not be sent is an operational problem to chase, not
        a reason to fail whatever asked for it.
        """
        if amount_minor <= 0:
            return False

        try:
            with session_scope() as session:
                payment = (
                    session.query(Payment)
                    .filter_by(order_id=order_id, status=PaymentStatus.COMPLETED)
                    .first()
                )
                if payment is None or not payment.transaction_id:
                    logger.error(
                        "No completed payment to refund against for order %s",
                        order_id,
                    )
                    return False
                reference = payment.transaction_id
                payment_id = payment.id

            response = requests.post(
                f"{PaymentService.PAYSTACK_BASE_URL}/refund",
                json={
                    "transaction": reference,
                    # Kobo, like every other amount Paystack takes.
                    "amount": int(amount_minor),
                    "merchant_note": reason,
                },
                headers={
                    "Authorization": f"Bearer {PaymentService.PAYSTACK_SECRET_KEY}"
                },
                timeout=20,
            )
            if response.status_code not in (200, 201):
                logger.error(
                    "Paystack refused a %s kobo refund on %s (HTTP %s): %s",
                    amount_minor,
                    reference,
                    response.status_code,
                    response.text[:500],
                )
                return False

            with session_scope() as session:
                payment = session.query(Payment).get(payment_id)
                if payment is not None:
                    # Partial by definition here: the buyer keeps the
                    # delivery they paid for, just at a lower price.
                    if payment.status == PaymentStatus.COMPLETED:
                        payment.transition_to(PaymentStatus.PARTIALLY_REFUNDED)
            logger.info(
                "Refunded %s kobo to the card for order %s (%s)",
                amount_minor,
                order_id,
                reason,
            )
            return True
        except Exception:
            logger.exception(
                "Could not refund %s kobo for order %s", amount_minor, order_id
            )
            return False

    @staticmethod
    def _dispatch_delivery(order_id: Optional[str]) -> None:
        """Ask a courier for this order, after its payment has committed.

        Swallows everything. Dispatch failing is already handled inside
        dispatch() by parking the delivery at AWAITING_DISPATCH; anything that
        escapes that is a bug here, and it must not turn a completed payment
        into a 500 for a buyer whose money has already moved.
        """
        if not order_id:
            return
        try:
            from app.delivery_pricing.dispatch import dispatch

            dispatch(order_id)

            # And tell the riders nearby that it exists. Without this the
            # only way to find a delivery is to be looking at the dashboard
            # at the moment someone pays.
            from app.deliveries.rider_alerts import alert_nearby_riders

            alert_nearby_riders(order_id)
        except Exception:
            logger.exception(
                "Dispatching the delivery for order %s failed outright", order_id
            )

    @staticmethod
    def _attach_paid_delivery(session, order, snapshot: Dict[str, Any]) -> None:
        """Attach the delivery to an order built from a paid checkout.

        Runs inside the completion transaction, so the order and its delivery
        commit together or not at all.

        Nothing here is allowed to fail the completion. The buyer has paid;
        the order must exist. A delivery that could not be attached is logged
        loudly and left for an operator, because the alternative -- rolling
        back an order someone has already been charged for -- is worse than
        any bookkeeping gap.
        """
        quote_id = (snapshot or {}).get("delivery_quote_id")
        if not quote_id:
            return

        try:
            from app.delivery_pricing.services import QuoteService
            from app.delivery_pricing.order_delivery import OrderDelivery

            quote = QuoteService.consume(
                session,
                quote_id,
                order.buyer_id,
                order.id,
                # Already paid. See consume() for why expiry stops applying
                # at this point.
                allow_expired=True,
            )

            delivery = OrderDelivery()
            delivery.order_id = order.id
            delivery.quote_id = quote.id
            delivery.fee_minor = quote.fee_minor
            delivery.breakdown = quote.breakdown
            delivery.distance_km = quote.distance_km
            delivery.strategy = quote.strategy
            delivery.strategy_version = quote.strategy_version
            delivery.pickup_lat = quote.pickup_lat
            delivery.pickup_lng = quote.pickup_lng
            delivery.dropoff_lat = quote.dropoff_lat
            delivery.dropoff_lng = quote.dropoff_lng
            delivery.solo_fee_minor = quote.fee_minor
            delivery.batch_opt_in = bool(snapshot.get("batch_opt_in", False))
            session.add(delivery)
            logger.info(
                "Order %s took delivery quote %s (%s kobo)",
                order.id,
                quote.id,
                quote.fee_minor,
            )
        except Exception:
            logger.exception(
                "Could not attach delivery quote %s to paid order %s -- the "
                "order stands and needs a delivery record created by hand",
                quote_id,
                order.id,
            )

    @staticmethod
    def _emit_payment_confirmed(payment: Payment):
        try:
            from app.realtime.event_manager import EventManager

            EventManager.emit_to_order(
                payment.order_id,
                "payment_confirmed",
                {
                    "payment_id": payment.id,
                    "order_id": payment.order_id,
                    "user_id": (
                        payment.order.buyer.user_id
                        if payment.order and payment.order.buyer
                        else None
                    ),
                    "amount": payment.amount,
                    "status": payment.status.value,
                    "transaction_id": payment.transaction_id,
                    "metadata": {
                        "method": payment.method.value if payment.method else None,
                        "order_number": (
                            payment.order.order_number if payment.order else None
                        ),
                    },
                },
            )
        except Exception as e:
            logger.warning(f"Failed to queue payment_confirmed event: {e}")

    @staticmethod
    def create_payment(
        order_id: str,
        amount: float,
        currency: str = "NGN",
        method: PaymentMethod = PaymentMethod.CARD,
        metadata: Optional[Dict] = None,
        idempotency_key: Optional[str] = None,
    ) -> Payment:
        """Create a new payment record"""
        import uuid

        # Charge-at-checkout is the escrow model. Under payment-at-handover the
        # buyer only ever pays at the door, through initialize_handover_payment,
        # so this entry point is closed to avoid taking money before delivery.
        if handover_mode():
            raise ValidationError(
                "This deployment takes payment at handover; charging at "
                "checkout is disabled."
            )

        with session_scope() as session:
            # Check idempotency if key provided
            if idempotency_key:
                existing_payment = (
                    session.query(Payment)
                    .filter_by(idempotency_key=idempotency_key)
                    .first()
                )
                if existing_payment:
                    return existing_payment

            # Validate order
            order = session.query(Order).options(joinedload(Order.buyer)).get(order_id)
            if not order:
                raise NotFoundError("Order not found")

            resolved_amount = PaymentService._resolve_order_payment_amount(
                order, amount
            )

            # Accept both PENDING and PENDING_PAYMENT for backward compatibility
            if order.status not in (OrderStatus.PENDING, OrderStatus.PENDING_PAYMENT):
                raise ValidationError(
                    f"Order is not in pending payment status. Current status: {order.status.value}"
                )

            # Convert string method to enum if needed
            if isinstance(method, str):
                try:
                    method = PaymentMethod(method)
                except ValueError:
                    raise ValidationError(f"Invalid payment method: {method}")

            # Create payment record
            payment = Payment(
                order_id=order_id,
                amount=resolved_amount,
                currency=currency,
                method=method,
                status=PaymentStatus.PENDING,
                gateway_response={},
                idempotency_key=idempotency_key or str(uuid.uuid4()),
            )

            session.add(payment)
            session.flush()

            wallet_payment_id = None

            if method == PaymentMethod.WALLET:
                if not order.buyer or not order.buyer.user_id:
                    raise ValidationError("Buyer account required for wallet payment")
                from app.wallet.services import WalletService

                payment.transaction_id = f"WALLET_{payment.id}"
                WalletService.pay_for_order(
                    order.buyer.user_id,
                    order_id,
                    payment.id,
                    resolved_amount,
                    currency=currency,
                )
                # Left PENDING on purpose: complete_payment() below does the
                # transition. Marking it COMPLETED here made complete_payment
                # read it as a duplicate ("already_completed") and skip
                # everything a first completion does -- reducing stock, the
                # Transaction row, clearing the paid items from the cart,
                # spending the chat discount, notifications and the seller
                # acceptance windows -- for every wallet payment.
                wallet_payment_id = payment.id
            elif method == PaymentMethod.CARD:
                PaymentService._initialize_paystack_transaction(payment, metadata)

            PaymentService._cache_payment(payment)

            if wallet_payment_id:
                session.flush()

        if wallet_payment_id:
            PaymentService.complete_payment(payment_id=wallet_payment_id)
            return PaymentService.get_payment(wallet_payment_id)

        return payment

    @staticmethod
    def initialize_checkout_payment(
        buyer_id: int,
        checkout_data: Dict[str, Any],
        idempotency_key: Optional[str] = None,
    ) -> Payment:
        """Payment-first checkout: reserve stock and start payment BEFORE
        any Order exists. The Order is only created once payment actually
        succeeds (see complete_checkout_payment), via the webhook or the
        browser-callback verification path.

        This is an ADDITIVE alternative to CartService.checkout_cart /
        PaymentService.create_payment, not a replacement for either --
        other parts of the system (mobile, background jobs, logistics) may
        already depend on the existing order-first flow, so it's left
        untouched and fully working.
        """
        import uuid
        from app.cart.services import CartService
        from app.orders.shipping import normalize_shipping_address
        from app.inventory.services import InventoryService

        # Payment-first checkout charges before the order exists -- the opposite
        # of payment-at-handover, where the order is placed unpaid and paid at
        # the door. Closed in handover mode.
        if handover_mode():
            raise ValidationError(
                "This deployment takes payment at handover; charging at "
                "checkout is disabled."
            )

        with session_scope() as session:
            if idempotency_key:
                # Scoped to the buyer, like checkout_cart's equivalent lookup.
                # Unscoped, a key that was guessed or leaked from another
                # account returned that account's Payment -- and a Payment
                # carries pending_checkout_data, which holds their shipping
                # address. A retry key is not a credential and must never be
                # able to act as one.
                existing = (
                    session.query(Payment)
                    .filter_by(idempotency_key=idempotency_key, buyer_id=buyer_id)
                    .first()
                )
                if existing:
                    return existing

            buyer = session.query(Buyer).options(joinedload(Buyer.user)).get(buyer_id)
            if not buyer or not buyer.user:
                raise NotFoundError("Buyer not found")

            cart = CartService.resolve_cart(session, buyer_id)
            if not cart or not cart.items:
                raise ValidationError("Cart is empty")

            CartService._validate_cart_items(cart.items)

            shipping_normalized = normalize_shipping_address(
                checkout_data.get("shipping_address"),
                saved_address=buyer.shipping_address,
                use_saved_address=checkout_data.get("use_saved_address", False),
            )

            subtotal = cart.subtotal()
            delivery_count = CartService.count_distinct_deliveries(cart)

            # A quote is read here, not consumed: this flow charges the buyer
            # before any order exists, and a quote is attached to an order.
            # complete_checkout_payment consumes it once there is something to
            # attach it to. Reading it now is what makes the buyer pay the fee
            # they were actually shown.
            delivery_quote_id = checkout_data.get("delivery_quote_id")
            if delivery_quote_id:
                from app.delivery_pricing.services import QuoteService

                if delivery_count > 1:
                    raise ValidationError(
                        "This basket has items from more than one market, "
                        "which needs a delivery quote per market. Please check "
                        "out from one market at a time for now."
                    )
                quote = QuoteService.peek(session, delivery_quote_id, buyer_id)
                shipping_fee = from_subunit(quote.fee_minor)
            else:
                shipping_fee = CartService._calculate_shipping_fee(
                    cart, shipping_normalized
                )
            # No tax/discount line here: Phase 0 deferred VAT (the old
            # flow's hardcoded 5% charge is a placeholder that contradicts
            # that decision) and there's no coupon system to discount
            # against yet. See app.orders.fees for the real Phase 0 fee
            # model (Service Fee, Reliability Fee estimate, capture ceiling).
            breakdown = build_fee_breakdown(
                subtotal,
                shipping_fee,
                reliability_fee_opted_in=bool(
                    checkout_data.get("reliability_fee_opted_in")
                ),
                delivery_count=delivery_count,
            )
            total = breakdown["total"]

            items_snapshot = []
            reserved_ids = []
            try:
                for cart_item in cart.items:
                    reservation = InventoryService.reserve_stock(
                        cart_item.product_id,
                        buyer_id,
                        cart_item.quantity,
                        variant_id=cart_item.variant_id,
                    )
                    reserved_ids.append(reservation.id)
                    items_snapshot.append(
                        {
                            "product_id": cart_item.product_id,
                            "variant_id": cart_item.variant_id,
                            "seller_id": cart_item.product.seller_id,
                            "quantity": cart_item.quantity,
                            "price": cart_item.product_price,
                            "reservation_id": reservation.id,
                        }
                    )
            except APIError:
                InventoryService.release_reservations(reserved_ids)
                raise

            payment = Payment(
                buyer_id=buyer_id,
                amount=total,
                currency="NGN",
                method=PaymentMethod.CARD,
                status=PaymentStatus.PENDING,
                gateway_response={},
                # Through json_safe: this is a JSON column, the snapshot is
                # full of money, and Decimal does not serialise. Without it
                # the whole payment-first checkout fails at flush time.
                pending_checkout_data=json_safe(
                    {
                        "items": items_snapshot,
                        "shipping_address": shipping_normalized,
                        "fulfilment_preference": checkout_data.get(
                            "fulfilment_preference", "auto"
                        ),
                        # Carried so completion can attach the delivery to the
                        # order it finally creates.
                        "delivery_quote_id": delivery_quote_id,
                        "batch_opt_in": bool(checkout_data.get("batch_opt_in", False)),
                        **breakdown,
                    }
                ),
                idempotency_key=idempotency_key or str(uuid.uuid4()),
            )
            session.add(payment)
            session.flush()

            try:
                PaymentService._initialize_paystack_transaction_for_checkout(
                    payment,
                    buyer.user.email,
                    platform=checkout_data.get("platform", "web"),
                )
            except Exception:
                # The reservations were taken before this point and are held in
                # their own transaction, so the rollback about to happen will
                # not free them. They would lapse on their own at the TTL, but
                # that is up to ten minutes of stock held for a checkout that
                # already failed -- long enough for the next buyer to be told
                # an in-stock item is unavailable.
                InventoryService.release_reservations(reserved_ids)
                raise

            PaymentService._cache_payment(payment)
            return payment

    @staticmethod
    def process_payment(payment_id: str, payment_data: Dict[str, Any]) -> Payment:
        """Process payment with Paystack"""
        resolved_id = payment_id
        gateway_response: Dict[str, Any] = {}
        result_status: Optional[PaymentStatus] = None

        with session_scope() as session:
            payment = session.query(Payment).get(payment_id)
            if not payment:
                raise NotFoundError("Payment not found")

            if payment.status != PaymentStatus.PENDING:
                raise ValidationError("Payment is not in pending status")

            try:
                if payment.method == PaymentMethod.CARD:
                    result = PaymentService._process_paystack_payment(
                        payment, payment_data
                    )
                elif payment.method == PaymentMethod.BANK_TRANSFER:
                    result = PaymentService._process_bank_transfer(
                        payment, payment_data
                    )
                else:
                    raise ValidationError(
                        f"Unsupported payment method: {payment.method}"
                    )

                if result["status"] != payment.status:
                    payment.transition_to(result["status"])
                if result.get("transaction_id"):
                    payment.transaction_id = result["transaction_id"]
                payment.gateway_response = result.get("gateway_response", {})
                result_status = result["status"]
                gateway_response = payment.gateway_response
                resolved_id = payment.id

                if result["status"] == PaymentStatus.COMPLETED:
                    payment.paid_at = datetime.utcnow()
                elif result["status"] == PaymentStatus.FAILED:
                    PaymentService._send_payment_notifications(
                        payment, PaymentStatus.FAILED
                    )

                session.flush()

            except Exception as e:
                logger.error(f"Payment processing failed: {str(e)}")
                # Direct assignment, not transition_to: this is error-recovery
                # cleanup and must not itself raise (e.g. if payment.status
                # was already advanced in-memory above before the failure).
                payment.status = PaymentStatus.FAILED
                payment.gateway_response = {"error": str(e)}
                session.flush()
                PaymentService._send_payment_notifications(
                    payment, PaymentStatus.FAILED
                )
                raise APIError("Payment processing failed", 500)

        if result_status == PaymentStatus.COMPLETED:
            PaymentService.complete_payment(
                payment_id=resolved_id,
                gateway_response=gateway_response,
            )

        return PaymentService.get_payment(resolved_id)

    @staticmethod
    def verify_payment(payment_id: str) -> Dict[str, Any]:
        """Verify payment status with Paystack and persist success when confirmed."""
        with session_scope() as session:
            payment = session.query(Payment).get(payment_id)
            if not payment:
                raise NotFoundError("Payment not found")

            if payment.status == PaymentStatus.COMPLETED:
                return {
                    "verified": True,
                    "amount": payment.amount,
                    "gateway_response": payment.gateway_response,
                    "already_completed": True,
                    # Payment-first checkout (initialize_checkout_payment) has
                    # no order at request time -- the client only learns the
                    # resulting order_id from this response, once it exists.
                    "order_id": payment.order_id,
                }

            if not payment.transaction_id:
                raise ValidationError("No transaction ID to verify")

            transaction_id = payment.transaction_id
            # Payment-first checkouts (see initialize_checkout_payment) have
            # no order yet -- route their completion through
            # complete_checkout_payment instead of complete_payment, which
            # assumes payment.order already exists at every step.
            is_checkout_payment = (
                payment.pending_checkout_data is not None and payment.order_id is None
            )
            # At-handover payments (HPAY_ reference) settle through the split
            # and must NOT credit a wallet -- route them to the handover
            # completion path, not the escrow complete_payment.
            is_handover_payment = bool(
                transaction_id and transaction_id.startswith("HPAY_")
            )

        try:
            response = requests.get(
                f"{PaymentService.PAYSTACK_BASE_URL}/transaction/verify/{transaction_id}",
                headers={
                    "Authorization": f"Bearer {PaymentService.PAYSTACK_SECRET_KEY}"
                },
                timeout=20,
            )

            if response.status_code == 200:
                data = response.json()
                if data["status"] and data["data"]["status"] == "success":
                    # The gateway confirmed the charge — from here on the user
                    # must see success. Local completion (inventory, ledger,
                    # notifications) can fail transiently (e.g. losing the race
                    # with the webhook); log it and let the webhook/verify
                    # retry reconcile instead of telling a paid user "failed".
                    try:
                        if is_handover_payment:
                            PaymentService.complete_handover_payment(
                                payment_id=payment_id,
                                gateway_response=data,
                            )
                        elif is_checkout_payment:
                            PaymentService.complete_checkout_payment(
                                payment_id=payment_id,
                                gateway_response=data,
                            )
                        else:
                            PaymentService.complete_payment(
                                payment_id=payment_id,
                                gateway_response=data,
                            )
                    except Exception:
                        logger.exception(
                            "Local completion failed after gateway-confirmed "
                            "success (payment %s); webhook will reconcile",
                            payment_id,
                        )
                    order_id = None
                    with session_scope() as session:
                        refreshed = session.query(Payment).get(payment_id)
                        if refreshed:
                            order_id = refreshed.order_id
                    return {
                        "verified": True,
                        "amount": data["data"]["amount"] / 100,
                        "gateway_response": data,
                        # None if local completion above failed (webhook will
                        # still reconcile it) or this wasn't a checkout
                        # payment to begin with.
                        "order_id": order_id,
                    }
                return {"verified": False, "gateway_response": data}
            raise APIError("Failed to verify payment with gateway", 500)

        except APIError:
            raise
        except Exception as e:
            logger.error(f"Payment verification failed: {str(e)}")
            raise APIError("Payment verification failed", 500)

    @staticmethod
    def get_payment(payment_id: str) -> Payment:
        """Get payment by ID with caching"""
        # Try cache first
        cache_key = PaymentService.PAYMENT_CACHE_KEY.format(payment_id=payment_id)
        cached = redis_client.get(cache_key)
        if cached:
            # For now, return None if cached to force DB lookup
            # TODO: Implement proper cache deserialization
            pass

        with session_scope() as session:
            payment = (
                session.query(Payment)
                .options(joinedload(Payment.order))
                .get(payment_id)
            )

            if not payment:
                raise NotFoundError("Payment not found")

            # Cache for 30 minutes
            PaymentService._cache_payment(payment)
            return payment

    @staticmethod
    def list_user_payments(
        user_id: str, page: int = 1, per_page: int = 20
    ) -> Dict[str, Any]:
        """List payments for a user"""
        with session_scope() as session:
            # Get user's orders
            orders = session.query(Order).filter_by(buyer_id=user_id).all()
            order_ids = [order.id for order in orders]

            # Get payments for these orders
            payments = (
                session.query(Payment)
                .filter(Payment.order_id.in_(order_ids))
                .order_by(Payment.created_at.desc())
                .offset((page - 1) * per_page)
                .limit(per_page)
                .all()
            )

            total = (
                session.query(Payment).filter(Payment.order_id.in_(order_ids)).count()
            )

            return {
                "payments": payments,
                "total": total,
                "page": page,
                "per_page": per_page,
                "pages": (total + per_page - 1) // per_page,
            }

    @staticmethod
    def handle_webhook(
        payload: Dict[str, Any],
        signature: str,
        raw_body: Optional[bytes] = None,
    ) -> bool:
        """Handle Paystack webhook"""
        try:
            if not PaymentService._verify_webhook_signature(signature, raw_body):
                logger.warning("Invalid webhook signature")
                return False

            event = payload.get("event")
            data = payload.get("data", {})

            if event == "charge.success":
                return PaymentService._handle_successful_charge(data)
            elif event == "transfer.success":
                return PaymentService._handle_successful_transfer(data)
            elif event in ("transfer.failed", "transfer.reversed"):
                # A reversal means the payout bounced back to our Paystack
                # balance after we had already debited the user's wallet, so it
                # settles exactly like a failure: mark the withdrawal failed and
                # return the money to the wallet. Leaving it unhandled (as it
                # was) meant the user stayed debited for a payout they never
                # received.
                return PaymentService._handle_failed_transfer(data, event=event)
            elif event == "charge.failed":
                return PaymentService._handle_failed_charge(data)
            else:
                logger.info(f"Unhandled webhook event: {event}")
                return True

        except Exception:
            # exception(), not error(str(e)): several of this codebase's own
            # error types stringify to nothing, so the old line logged
            # "Webhook handling failed: " and left no way to find out what
            # had actually gone wrong.
            logger.exception("Webhook handling failed")
            return False

    # ==================== PRIVATE METHODS ====================

    @staticmethod
    def _resolve_subaccount_split(order: Order) -> Optional[Dict[str, str]]:
        """Return Paystack subaccount code when order has a single registered seller."""
        seller_ids = {item.seller_id for item in order.items if item.seller_id}
        if len(seller_ids) != 1:
            return None

        seller_id = next(iter(seller_ids))
        seller = (
            order.items[0].seller
            if order.items and order.items[0].seller_id == seller_id
            else None
        )
        if not seller:
            with session_scope() as session:
                seller = session.query(Seller).get(seller_id)
        if not seller or not seller.paystack_subaccount_code:
            return None

        return {"subaccount_code": seller.paystack_subaccount_code}

    # ==================== PAYMENT-AT-HANDOVER + DYNAMIC SPLIT ====================
    #
    # The model Paystack approved for Markt's live account (2026-12-11): the
    # order is placed unpaid, the seller fulfils and a rider delivers, and the
    # buyer pays at handover through a single charge that Paystack splits to the
    # seller's and rider's subaccounts, Markt keeping the remainder on the main
    # account. Markt never holds customer funds. Gated on PAYMENT_MODE=handover
    # (app.payments.mode); the escrow paths above are untouched.

    @staticmethod
    def _resolve_handover_rider_subaccount(session, order_id: str) -> Optional[str]:
        """The Paystack subaccount of the rider currently delivering this order.

        Single-order assignment first (the path that works end-to-end today),
        then the batched run: the order's DeliveryRunOrder -> its run -> the
        run's one ACCEPTED rider. Returns None when no rider is assigned yet or
        the assigned rider has not set up a payout account.
        """
        from app.deliveries.models import (
            AssignmentStatus,
            DeliveryOrderAssignment,
            DeliveryRunAssignment,
            DeliveryRunOrder,
            DeliveryUser,
        )

        rider_id = None
        assignment = (
            session.query(DeliveryOrderAssignment)
            .filter_by(order_id=order_id, status=AssignmentStatus.ACCEPTED)
            .order_by(DeliveryOrderAssignment.assigned_at.desc())
            .first()
        )
        if assignment:
            rider_id = assignment.delivery_user_id
        else:
            run_order = (
                session.query(DeliveryRunOrder).filter_by(order_id=order_id).first()
            )
            if run_order:
                run_assignment = (
                    session.query(DeliveryRunAssignment)
                    .filter_by(
                        delivery_run_id=run_order.delivery_run_id,
                        status=AssignmentStatus.ACCEPTED,
                    )
                    .first()
                )
                if run_assignment:
                    rider_id = run_assignment.delivery_user_id

        if not rider_id:
            return None
        rider = session.query(DeliveryUser).get(rider_id)
        return rider.paystack_subaccount_code if rider else None

    @staticmethod
    def order_has_completed_payment(order_id: str) -> bool:
        """True when a COMPLETED payment exists for the order.

        The release gate for payment-at-handover: goods are handed over only
        once the charge is confirmed. Read-only.
        """
        with read_scope() as session:
            return (
                session.query(Payment.id)
                .filter_by(order_id=order_id, status=PaymentStatus.COMPLETED)
                .first()
                is not None
            )

    @staticmethod
    def _handover_ready(session, order_id: str) -> bool:
        """True once a rider is at the door with the goods -- the only point
        the buyer is asked to pay.

        That is the single-order assignment at DELIVERED_PENDING_QR, or the
        batched run_order at QR_ISSUED: the same states at which the POD code
        is issued. Paying before this would be paying before the goods are
        there to hand over.
        """
        from app.deliveries.models import (
            AssignmentStatus,
            DeliveryOrderAssignment,
            DeliveryRunOrder,
            DeliveryRunOrderPodStatus,
            LogisticalStatus,
        )

        assignment = (
            session.query(DeliveryOrderAssignment)
            .filter_by(order_id=order_id, status=AssignmentStatus.ACCEPTED)
            .order_by(DeliveryOrderAssignment.assigned_at.desc())
            .first()
        )
        if assignment and assignment.logistical_status == (
            LogisticalStatus.DELIVERED_PENDING_QR
        ):
            return True

        run_order = session.query(DeliveryRunOrder).filter_by(order_id=order_id).first()
        if run_order and run_order.pod_status == DeliveryRunOrderPodStatus.QR_ISSUED:
            return True

        return False

    @staticmethod
    def _build_handover_split(session, order):
        """Build the Paystack inline split and the share breakdown for an order.

        Requires a single seller with a subaccount (multi-seller orders are
        blocked at checkout) and, when a rider is assigned, that rider's
        subaccount. Raises ValidationError when the seller is not payable --
        without the seller's subaccount there is nothing to split to and Markt
        must not take the whole charge.
        """
        from main.config import settings
        from app.payments.split import compute_handover_shares, build_paystack_split

        seller_split = PaymentService._resolve_subaccount_split(order)
        if not seller_split:
            raise ValidationError(
                "This order has no single seller payout account configured; "
                "a handover split cannot be built."
            )
        seller_subaccount = seller_split["subaccount_code"]
        rider_subaccount = PaymentService._resolve_handover_rider_subaccount(
            session, order.id
        )

        shares = compute_handover_shares(
            subtotal=order.subtotal,
            shipping_fee=order.shipping_fee,
            service_fee=order.service_fee,
            total=order.total,
            commission_rate=Decimal(str(settings.PLATFORM_COMMISSION_RATE)),
        )

        if shares.rider > 0 and not rider_subaccount:
            # The rider has earned a share but has no subaccount to receive it.
            # Folding it into Markt's remainder would mean Markt holding the
            # rider's money -- exactly what this model exists to avoid -- so
            # refuse rather than silently misroute. Assignment-time setup
            # (rider payout account required before accepting) is the real
            # guard; this is the backstop.
            raise ValidationError(
                "The assigned rider has no Paystack payout account; "
                "delivery earnings cannot be split to them."
            )

        split = build_paystack_split(
            seller_subaccount=seller_subaccount,
            seller_share=shares.seller,
            rider_subaccount=rider_subaccount,
            rider_share=shares.rider,
        )
        return split, shares

    @staticmethod
    def initialize_handover_payment(order_id: str, platform: str = "web") -> Payment:
        """Start the at-handover charge for an order whose goods are ready to
        hand over, splitting it to the seller and rider subaccounts.

        Reuses any still-PENDING handover payment for the order (a buyer who
        taps pay twice gets one payment, re-initialized), and refuses when the
        order is already paid.
        """
        import uuid

        from main.config import settings

        with session_scope() as session:
            order = (
                session.query(Order)
                .options(joinedload(Order.buyer).joinedload(Buyer.user))
                .get(order_id)
            )
            if not order:
                raise NotFoundError("Order not found")
            if not order.buyer or not order.buyer.user:
                raise ValidationError("Order has no buyer to charge")

            if not PaymentService._handover_ready(session, order_id):
                raise ValidationError(
                    "This order is not ready for handover payment yet -- the "
                    "rider must be at the door with the goods before you pay."
                )

            existing = (
                session.query(Payment)
                .filter_by(order_id=order_id)
                .order_by(Payment.created_at.desc())
                .all()
            )
            if any(p.status == PaymentStatus.COMPLETED for p in existing):
                raise ConflictError("This order has already been paid")

            payment = next(
                (p for p in existing if p.status == PaymentStatus.PENDING), None
            )
            if payment is None:
                payment = Payment(
                    order_id=order_id,
                    amount=PaymentService._resolve_order_payment_amount(order, None),
                    currency=settings.PAYMENT_CURRENCY,
                    method=PaymentMethod.CARD,
                    status=PaymentStatus.PENDING,
                    gateway_response={},
                    idempotency_key=f"handover:{order_id}:{uuid.uuid4()}",
                )
                session.add(payment)
                session.flush()

            split, shares = PaymentService._build_handover_split(session, order)
            buyer_email = order.buyer.user.email

            PaymentService._initialize_handover_transaction(
                payment, buyer_email, split, platform=platform
            )
            PaymentService._cache_payment(payment)
            return payment

    @staticmethod
    def _initialize_handover_transaction(
        payment: Payment, buyer_email: str, split: Dict[str, Any], platform: str = "web"
    ):
        """Initialize a Paystack transaction carrying the dynamic split.

        Reference is HPAY_<payment_id> and metadata type is "handover" so the
        webhook routes it to complete_handover_payment rather than the escrow
        completion paths.
        """
        from main.config import settings

        base_url = settings.API_BASE_URL
        if not base_url:
            try:
                from flask import request

                if request:
                    base_url = f"{request.scheme}://{request.host}"
            except Exception:
                base_url = "http://localhost:8000"

        reference = f"HPAY_{payment.id}"
        callback_url = (
            f"{base_url}/api/v1/payments/callback/{payment.id}?platform={platform}"
        )
        payload = {
            "amount": to_subunit(payment.amount),
            "email": buyer_email,
            "currency": payment.currency,
            "reference": reference,
            "callback_url": callback_url,
            "split": split,
            "metadata": {
                "payment_id": payment.id,
                "order_id": payment.order_id,
                "type": "handover",
            },
        }

        try:
            response = requests.post(
                f"{PaymentService.PAYSTACK_BASE_URL}/transaction/initialize",
                json=payload,
                headers={
                    "Authorization": f"Bearer {PaymentService.PAYSTACK_SECRET_KEY}"
                },
                timeout=20,
            )
        except Exception as e:
            logger.error(f"Paystack handover initialization failed: {e!r}")
            raise APIError("Payment initialization failed", 500)

        if response.status_code == 200:
            data = response.json()
            payment.gateway_response = data
            payment.transaction_id = data["data"]["reference"]
        else:
            logger.error(
                "Paystack rejected the handover for payment %s (HTTP %s): %s",
                payment.id,
                response.status_code,
                response.text[:500],
            )
            raise APIError("Failed to initialize payment", 500)

    @staticmethod
    def complete_handover_payment(
        *,
        payment_id: Optional[str] = None,
        reference: Optional[str] = None,
        gateway_response: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Completion path for an at-handover payment.

        Marks the payment COMPLETED, records that Paystack has already split the
        funds (order.paystack_split_used = True, which permanently disables
        wallet settlement for the order), advances the order lifecycle, and
        notifies. Crucially does NOT credit any wallet: the seller and rider
        were paid directly in the split. Idempotent and row-locked, like the
        escrow completion paths.
        """
        if not payment_id and not reference:
            return False

        with session_scope() as session:
            query = session.query(Payment).with_for_update()
            if payment_id:
                payment = query.filter_by(id=payment_id).first()
            else:
                payment = query.filter_by(transaction_id=reference).first()

            if not payment:
                logger.warning(
                    "complete_handover_payment: payment not found (id=%s, ref=%s)",
                    payment_id,
                    reference,
                )
                return False

            already_completed = payment.status == PaymentStatus.COMPLETED
            if not already_completed:
                payment.transition_to(PaymentStatus.COMPLETED)
                payment.paid_at = datetime.utcnow()
                if gateway_response is not None:
                    payment.gateway_response = gateway_response

            order = payment.order
            if order:
                # The split has already settled the seller and rider; mark it
                # so the wallet settlement worker leaves this order alone.
                order.paystack_split_used = True
                if order.status in (
                    OrderStatus.PENDING,
                    OrderStatus.PENDING_PAYMENT,
                    OrderStatus.READY_FOR_DELIVERY,
                ):
                    # Payment lands at handover, so the order is already out for
                    # delivery -- keep it there; POD confirmation marks it
                    # DELIVERED. A not-yet-dispatched order (defensive) is moved
                    # to READY_FOR_DELIVERY.
                    if order.status in (
                        OrderStatus.PENDING,
                        OrderStatus.PENDING_PAYMENT,
                    ):
                        order.status = OrderStatus.READY_FOR_DELIVERY
                    if not order.order_number:
                        order.order_number = order.generate_order_number()

            session.flush()

            if not already_completed:
                PaymentService._send_payment_notifications(
                    payment, PaymentStatus.COMPLETED, notify_seller=False
                )
                PaymentService._emit_payment_confirmed(payment)

            PaymentService._invalidate_payment_cache(payment.id)

        return True

    @staticmethod
    def _initialize_paystack_transaction(
        payment: Payment, metadata: Optional[Dict] = None
    ):
        """Initialize Paystack transaction"""
        try:
            from main.config import settings

            order = payment.order
            buyer = order.buyer.user

            # Build callback URL using configured base URL
            base_url = settings.API_BASE_URL
            if not base_url:
                # Fallback: try to construct from request if available
                try:
                    from flask import request

                    if request:
                        base_url = f"{request.scheme}://{request.host}"
                except:
                    base_url = "http://localhost:8000"  # Final fallback

            # Carry the originating platform through Paystack's redirect so the
            # final callback knows whether to send the user back to the mobile
            # app (deep link) or the web app.
            platform = (metadata or {}).get("platform", "web")
            callback_url = (
                f"{base_url}/api/v1/payments/callback/{payment.id}"
                f"?platform={platform}"
            )

            payload = {
                "amount": to_subunit(payment.amount),
                "email": buyer.email,
                "currency": payment.currency,
                "reference": f"PAY_{payment.id}",
                "callback_url": callback_url,
                "metadata": {
                    "payment_id": payment.id,
                    "order_id": payment.order_id,
                    "buyer_id": buyer.id,
                    **(metadata or {}),
                },
            }

            # Escrow is held in Markt's own wallet ledger and released to
            # sellers on delivery (see WalletService.settle_order_item), not
            # via Paystack's live subaccount split -- splitting at charge time
            # would pay sellers before delivery is even confirmed.
            response = requests.post(
                f"{PaymentService.PAYSTACK_BASE_URL}/transaction/initialize",
                json=payload,
                headers={
                    "Authorization": f"Bearer {PaymentService.PAYSTACK_SECRET_KEY}"
                },
                timeout=20,
            )

            if response.status_code == 200:
                data = response.json()
                payment.gateway_response = data
                payment.transaction_id = data["data"]["reference"]
            else:
                # Paystack says exactly what it did not like ("email must be
                # a valid email", "amount too low"). Throwing that away left
                # a log line with nothing in it and no way to tell a bad
                # payload from a dead gateway.
                logger.error(
                    "Paystack rejected the transaction for payment %s " "(HTTP %s): %s",
                    payment.id,
                    response.status_code,
                    response.text[:500],
                )
                raise APIError("Failed to initialize payment", 500)

        except Exception as e:
            logger.error(f"Paystack initialization failed: {e!r}")
            raise APIError("Payment initialization failed", 500)

    @staticmethod
    def _initialize_paystack_transaction_for_checkout(
        payment: Payment, buyer_email: str, platform: str = "web"
    ):
        """Same as _initialize_paystack_transaction, but for a payment-first
        checkout (see initialize_checkout_payment) where no Order exists
        yet -- can't read payment.order like the original does."""
        try:
            from main.config import settings

            base_url = settings.API_BASE_URL
            if not base_url:
                try:
                    from flask import request

                    if request:
                        base_url = f"{request.scheme}://{request.host}"
                except:
                    base_url = "http://localhost:8000"

            callback_url = (
                f"{base_url}/api/v1/payments/callback/{payment.id}"
                f"?platform={platform}"
            )

            payload = {
                "amount": to_subunit(payment.amount),
                "email": buyer_email,
                "currency": payment.currency,
                "reference": f"PAY_{payment.id}",
                "callback_url": callback_url,
                "metadata": {
                    "payment_id": payment.id,
                    "buyer_id": payment.buyer_id,
                    "type": "checkout",
                },
            }

            response = requests.post(
                f"{PaymentService.PAYSTACK_BASE_URL}/transaction/initialize",
                json=payload,
                headers={
                    "Authorization": f"Bearer {PaymentService.PAYSTACK_SECRET_KEY}"
                },
                timeout=20,
            )

            if response.status_code == 200:
                data = response.json()
                payment.gateway_response = data
                payment.transaction_id = data["data"]["reference"]
            else:
                logger.error(
                    "Paystack rejected the checkout for payment %s " "(HTTP %s): %s",
                    payment.id,
                    response.status_code,
                    response.text[:500],
                )
                raise APIError("Failed to initialize payment", 500)

        except Exception as e:
            logger.error(f"Paystack checkout initialization failed: {e!r}")
            raise APIError("Payment initialization failed", 500)

    @staticmethod
    def _process_paystack_payment(
        payment: Payment, payment_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Process payment with Paystack"""
        try:
            # For card payments, we need to charge the card
            payload = {
                "amount": to_subunit(payment.amount),
                "email": payment.order.buyer.user.email,
                "currency": payment.currency,
                "reference": payment.transaction_id,
                "authorization_code": payment_data.get("authorization_code"),
                "metadata": {"payment_id": payment.id, "order_id": payment.order_id},
            }

            response = requests.post(
                f"{PaymentService.PAYSTACK_BASE_URL}/transaction/charge_authorization",
                json=payload,
                headers={
                    "Authorization": f"Bearer {PaymentService.PAYSTACK_SECRET_KEY}"
                },
                timeout=20,
            )

            if response.status_code == 200:
                data = response.json()
                if data["status"] and data["data"]["status"] == "success":
                    return {
                        "status": PaymentStatus.COMPLETED,
                        "transaction_id": data["data"]["reference"],
                        "gateway_response": data,
                    }
                else:
                    return {"status": PaymentStatus.FAILED, "gateway_response": data}
            else:
                raise APIError("Payment processing failed", 500)

        except Exception as e:
            logger.error(f"Paystack payment processing failed: {str(e)}")
            raise APIError("Payment processing failed", 500)

    @staticmethod
    def _process_bank_transfer(
        payment: Payment, payment_data: Dict[str, Any]
    ) -> Dict[str, Any]:
        """
        Process bank transfer payment using Paystack's Charge API.

        The typical flow is:
        1. Frontend collects bank details securely (e.g. account number + bank code).
        2. Frontend sends a `bank` object in `payment_data` to this endpoint.
        3. We call Paystack `/charge` with those details and mark the payment as
           PENDING while we wait for webhook confirmation (`charge.success`).
        """
        try:
            bank_details = payment_data.get("bank")
            if not bank_details:
                raise ValidationError(
                    "Bank details are required for bank transfer payments"
                )

            order = payment.order
            if not order or not order.buyer or not order.buyer.user:
                raise ValidationError("Associated order/buyer information is missing")

            payload: Dict[str, Any] = {
                "amount": to_subunit(payment.amount),
                "email": order.buyer.user.email,
                "currency": payment.currency,
                "bank": bank_details,
                "metadata": {
                    "payment_id": payment.id,
                    "order_id": payment.order_id,
                    "buyer_id": order.buyer.user.id,
                    "method": "bank_transfer",
                },
            }

            # Reuse the same reference style used elsewhere so we can match
            # incoming webhooks back to this payment.
            payload["reference"] = payment.transaction_id or f"PAY_{payment.id}"

            response = requests.post(
                f"{PaymentService.PAYSTACK_BASE_URL}/charge",
                json=payload,
                headers={
                    "Authorization": f"Bearer {PaymentService.PAYSTACK_SECRET_KEY}"
                },
                timeout=20,
            )

            if response.status_code != 200:
                logger.error(
                    "Paystack bank transfer charge failed with status %s: %s",
                    response.status_code,
                    response.text,
                )
                raise APIError("Bank transfer initialization failed", 500)

            data = response.json()

            # For bank payments Paystack typically returns a pending status while
            # waiting for customer action/OTP. We keep our Payment in PENDING and
            # rely on the webhook (`charge.success`) to mark it COMPLETED.
            if not data.get("status"):
                return {
                    "status": PaymentStatus.FAILED,
                    "gateway_response": data,
                }

            reference = (
                data.get("data", {}).get("reference")
                or data.get("data", {}).get("id")
                or payload["reference"]
            )

            return {
                "status": PaymentStatus.PENDING,
                "transaction_id": reference,
                "gateway_response": data,
            }

        except APIError:
            # Already logged / wrapped, just bubble up
            raise
        except Exception as e:
            logger.error(f"Bank transfer processing failed: {str(e)}")
            raise APIError("Bank transfer processing failed", 500)

    @staticmethod
    def _verify_webhook_signature(signature: str, raw_body: Optional[bytes]) -> bool:
        """Verify Paystack webhook signature against the raw request body."""
        if not signature or not raw_body:
            return False
        try:
            computed_signature = hmac.new(
                PaymentService.PAYSTACK_SECRET_KEY.encode("utf-8"),
                raw_body,
                hashlib.sha512,
            ).hexdigest()
            return hmac.compare_digest(computed_signature, signature)
        except Exception:
            return False

    @staticmethod
    def _handle_successful_charge(data: Dict[str, Any]) -> bool:
        """Handle successful charge webhook"""
        reference = data.get("reference")
        if not reference:
            return False

        metadata = data.get("metadata") or {}
        if reference.startswith("TOP_") or metadata.get("type") == "wallet_topup":
            from app.wallet.services import WalletService

            return WalletService.complete_topup(reference, data)

        # Markt Business plan payments (app.business.subscription_checkout).
        if (
            reference.startswith("SUB_")
            or metadata.get("type") == "business_subscription"
        ):
            from app.business.subscription_checkout import complete_subscription

            return complete_subscription(reference, data)

        # Payment-at-handover (the split model). A single reference prefix plus
        # the metadata type, mirroring the checkout detection below -- a
        # replayed or dashboard-retried event may drop the metadata, but the
        # HPAY_ reference is set by us and survives.
        if reference.startswith("HPAY_") or metadata.get("type") == "handover":
            return PaymentService.complete_handover_payment(
                reference=reference,
                gateway_response=data,
            )

        # Which completion path this is was decided purely by metadata Paystack
        # echoes back. When that echo is missing -- a replayed event, a manual
        # retry from the dashboard, a gateway that trims unknown fields -- a
        # payment-first checkout fell through to complete_payment, which
        # assumes an order already exists. The payment went COMPLETED, no
        # order was ever built, and the buyer had paid for nothing.
        #
        # So ask our own database instead, and keep the metadata as a hint.
        # A Payment carrying pending_checkout_data is a payment-first
        # checkout by construction; nothing else sets that column.
        is_checkout = metadata.get("type") == "checkout"
        if not is_checkout:
            with read_scope() as session:
                payment = (
                    session.query(Payment).filter_by(transaction_id=reference).first()
                )
                is_checkout = bool(payment and payment.pending_checkout_data)

        if is_checkout:
            return PaymentService.complete_checkout_payment(
                reference=reference,
                gateway_response=data,
            )

        return PaymentService.complete_payment(
            reference=reference,
            gateway_response=data,
        )

    @staticmethod
    def _handle_failed_charge(data: Dict[str, Any]) -> bool:
        """Handle failed charge webhook"""
        try:
            reference = data.get("reference")
            if not reference:
                return False

            with session_scope() as session:
                payment = (
                    session.query(Payment).filter_by(transaction_id=reference).first()
                )
                if not payment:
                    return False

                # Webhooks can be delivered more than once; treat a repeat
                # failure notification as a no-op instead of erroring, and
                # let transition_to reject a stale failure arriving after
                # the payment already completed elsewhere.
                already_failed = payment.status == PaymentStatus.FAILED
                if not already_failed:
                    payment.transition_to(PaymentStatus.FAILED)
                payment.gateway_response = data
                session.flush()

                # Payment-first checkout (14.6: release reservations on
                # payment failure): the order was never created, so free
                # the stock immediately rather than waiting out the TTL.
                snapshot = payment.pending_checkout_data
                if not already_failed and snapshot:
                    from app.inventory.services import InventoryService

                    InventoryService.release_reservations(
                        [
                            item["reservation_id"]
                            for item in snapshot.get("items", [])
                            if item.get("reservation_id")
                        ]
                    )

                # Send failure notification
                PaymentService._send_payment_notifications(
                    payment, PaymentStatus.FAILED
                )

                # Emit real-time update
                PaymentService._emit_payment_update(payment)

                return True

        except Exception as e:
            logger.error(f"Failed to handle failed charge: {str(e)}")
            return False

    @staticmethod
    def _handle_successful_transfer(data: Dict[str, Any]) -> bool:
        """Handle successful transfer webhook (wallet withdrawals)."""
        from app.wallet.services import WalletService

        reference = data.get("reference") or data.get("transfer_code")
        if not reference:
            return False
        return WalletService.complete_withdrawal_transfer(reference)

    @staticmethod
    def _handle_failed_transfer(
        data: Dict[str, Any], event: str = "transfer.failed"
    ) -> bool:
        """Handle a failed or reversed transfer webhook and refund the wallet."""
        from app.wallet.services import WalletService

        reference = data.get("reference") or data.get("transfer_code")
        if not reference:
            return False
        default_reason = (
            "Paystack transfer reversed"
            if event == "transfer.reversed"
            else "Paystack transfer failed"
        )
        reason = data.get("reason") or default_reason
        return WalletService.fail_withdrawal_transfer(reference, reason)

    @staticmethod
    def _failure_reason(payment: Payment) -> str:
        """The gateway's own words for why a payment failed.

        Paystack puts a human-readable line in `gateway_response`; it is what
        the buyer needs ("Insufficient funds" tells them what to do, "your
        payment failed" does not). Shaped defensively because the column is
        free-form JSON.
        """
        raw = payment.gateway_response
        if isinstance(raw, dict):
            for key in ("gateway_response", "message", "reason"):
                value = raw.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            data = raw.get("data")
            if isinstance(data, dict):
                value = data.get("gateway_response")
                if isinstance(value, str) and value.strip():
                    return value.strip()
        elif isinstance(raw, str) and raw.strip():
            return raw.strip()
        return ""

    @staticmethod
    def _send_payment_notifications(
        payment: Payment, status: PaymentStatus, notify_seller: bool = True
    ):
        """Send payment notifications.

        ``notify_seller`` is True for the escrow flow, where payment completion
        is the first the seller hears of the order. Under payment-at-handover
        the seller is already notified at order placement (they fulfil before
        the buyer pays), so the handover completion passes False to avoid
        telling them to pack an order they packed and handed over.
        """
        try:
            order = payment.order
            buyer = order.buyer.user

            if status == PaymentStatus.COMPLETED:
                # What both emails need, read here while the order is loaded.
                items = [
                    {
                        "product_name": (item.product.name if item.product else "Item"),
                        "quantity": item.quantity,
                        "price": item.price,
                    }
                    for item in (order.items or [])
                ]

                # Notify buyer: their receipt.
                NotificationService.create_notification(
                    user_id=buyer.id,
                    notification_type=NotificationType.PAYMENT_SUCCESS,
                    reference_type="payment",
                    reference_id=payment.id,
                    metadata_={
                        "order_id": payment.order_id,
                        "order_number": order.order_number,
                        "amount": payment.amount,
                        "currency": payment.currency,
                        "reference": payment.transaction_id or "",
                        # The enum's value: metadata is stored as JSON, and the
                        # bare member made this notification -- and the seller's
                        # ORDER_PLACED after it -- fail for every payment.
                        "method": getattr(payment.method, "value", payment.method),
                        "items": items,
                    },
                )

                # Notify seller: they have sold something and need to pack it.
                #
                # This used to send the seller PAYMENT_SUCCESS, so a seller's
                # "you made a sale" email was the buyer's receipt -- addressed
                # to them, ending "keep this email as your receipt", and
                # saying nothing about what to pack or that a rider is coming.
                if order.items and notify_seller:
                    seller_id = order.items[0].product.seller.user_id
                    NotificationService.create_notification(
                        user_id=seller_id,
                        notification_type=NotificationType.ORDER_PLACED,
                        reference_type="order",
                        reference_id=payment.order_id,
                        metadata_={
                            "role": "seller",
                            "order_id": payment.order_id,
                            "order_number": order.order_number,
                            "total": order.total,
                            "amount": payment.amount,
                            "currency": payment.currency,
                            "buyer_name": getattr(buyer, "username", "") or "",
                            "items": items,
                        },
                    )

            elif status == PaymentStatus.FAILED:
                # Notify buyer of failure
                NotificationService.create_notification(
                    user_id=buyer.id,
                    notification_type=NotificationType.PAYMENT_FAILED,
                    reference_type="payment",
                    reference_id=payment.id,
                    metadata_={
                        "order_id": payment.order_id,
                        "order_number": order.order_number,
                        "amount": payment.amount,
                        "currency": payment.currency,
                        "reason": PaymentService._failure_reason(payment),
                    },
                )

        except Exception as e:
            logger.error(f"Failed to send payment notifications: {str(e)}")

    @staticmethod
    def _emit_payment_update(payment: Payment):
        """Emit real-time payment update using centralized emission"""
        try:
            from main.sockets import emit_to_room

            # Emit to buyer
            buyer_room = f"buyer_{payment.order.buyer.id}"
            emit_to_room(
                buyer_room,
                "payment_update",
                {
                    "payment_id": payment.id,
                    "status": payment.status.value,
                    "amount": payment.amount,
                    "updated_at": payment.updated_at.isoformat(),
                },
                namespace="/orders",
            )

            # Emit to seller if applicable
            if payment.order.items:
                seller_room = f"seller_{payment.order.items[0].product.seller.id}"
                emit_to_room(
                    seller_room,
                    "payment_update",
                    {
                        "payment_id": payment.id,
                        "status": payment.status.value,
                        "amount": payment.amount,
                        "updated_at": payment.updated_at.isoformat(),
                    },
                    namespace="/orders",
                )

        except Exception as e:
            logger.error(f"Failed to emit payment update: {str(e)}")

    @staticmethod
    def _cache_payment(payment: Payment):
        """Cache payment data"""
        try:
            cache_key = PaymentService.PAYMENT_CACHE_KEY.format(payment_id=payment.id)
            # Convert payment object to JSON-serializable dict
            payment_data = {
                "id": payment.id,
                "order_id": payment.order_id,
                "amount": payment.amount,
                "currency": payment.currency,
                "method": payment.method.value if payment.method else None,
                "status": payment.status.value if payment.status else None,
                "transaction_id": payment.transaction_id,
                "gateway_response": payment.gateway_response,
                "paid_at": payment.paid_at.isoformat() if payment.paid_at else None,
                "created_at": (
                    payment.created_at.isoformat() if payment.created_at else None
                ),
                "updated_at": (
                    payment.updated_at.isoformat() if payment.updated_at else None
                ),
            }
            redis_client.setex(
                cache_key, PaymentService.CACHE_EXPIRY, str(payment_data)
            )
        except Exception as e:
            logger.warning(f"Failed to cache payment: {str(e)}")

    @staticmethod
    def _invalidate_payment_cache(payment_id: str):
        """Invalidate payment cache"""
        try:
            cache_key = PaymentService.PAYMENT_CACHE_KEY.format(payment_id=payment_id)
            redis_client.delete(cache_key)
        except Exception as e:
            logger.warning(f"Failed to invalidate payment cache: {str(e)}")
