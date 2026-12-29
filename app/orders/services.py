# python imports
from datetime import datetime, timedelta
import logging
from typing import Any, Dict, List, Optional

from sqlalchemy.exc import SQLAlchemyError

# project imports
from external.database import db
from app.libs.session import session_scope, read_scope
from app.libs.money import money_to_float
from app.libs.errors import (
    NotFoundError,
    ValidationError,
    ConflictError,
    ForbiddenError,
    APIError,
)
from app.libs.pagination import Paginator

from app.cart.models import Cart, CartItem
from app.notifications.models import NotificationType
from app.notifications.services import NotificationService
from app.products.models import Product
from app.media.models import ProductImage
from app.payments.models import Payment, PaymentStatus
from app.users.models import Buyer
from app.products.services import ProductService

# app imports
from .snapshot import product_snapshot
from .models import (
    Order,
    OrderStatus,
    OrderItem,
    FulfilmentPreference,
    ShippingAddress,
    Shipment,
    OrderReturn,
    OrderReturnStatus,
)
from app.orders.shipping import (
    normalize_shipping_address,
    shipping_address_to_model_kwargs,
)
from app.orders.events import ActorType, OrderEventService, OrderEventType
from app.business.orders import stamp_business_order

logger = logging.getLogger(__name__)

BUYER_CANCELLABLE_STATUSES = {
    OrderStatus.PENDING_PAYMENT,
    OrderStatus.PENDING,
    OrderStatus.PROCESSING,
    OrderStatus.READY_FOR_DELIVERY,
}

RETURNABLE_ORDER_STATUSES = {
    OrderStatus.SHIPPED,
    OrderStatus.DELIVERED,
}

# Order statuses that roll up from item progress (#5). Pre-payment
# (PENDING_PAYMENT) and terminal (CANCELLED/RETURNED/FAILED) states are owned
# by the payment and cancellation paths, and DELIVERED by the buyer/rider POD
# confirmation -- so a seller advancing an item only ever rolls the order
# between these three.
ROLLABLE_ORDER_STATUSES = {
    OrderStatus.READY_FOR_DELIVERY,
    OrderStatus.PROCESSING,
    OrderStatus.SHIPPED,
}

# Least-advanced active item wins: an order is only as far along as its
# least-advanced item. A PENDING item (the seller hasn't started) keeps the
# order at READY_FOR_DELIVERY rather than letting it claim PROCESSING.
_ITEM_STATUS_RANK = {
    OrderItem.Status.PENDING: 0,
    OrderItem.Status.PROCESSING: 1,
    OrderItem.Status.SHIPPED: 2,
    OrderItem.Status.DELIVERED: 3,
}
_ITEM_TO_ORDER_STATUS = {
    OrderItem.Status.PENDING: OrderStatus.READY_FOR_DELIVERY,
    OrderItem.Status.PROCESSING: OrderStatus.PROCESSING,
    OrderItem.Status.SHIPPED: OrderStatus.SHIPPED,
    OrderItem.Status.DELIVERED: OrderStatus.DELIVERED,
}


def roll_up_order_status(item_statuses):
    """Return the order-level status that rolls up from an order's item
    statuses (least-advanced active item wins, #5), or None when the items
    don't determine one.

    CANCELLED items are excluded: a single declined item among shipped ones
    must not drag the whole order backwards. When every item is cancelled there
    is no active item to roll up from, so this returns None and the
    cancellation path owns the terminal order status. (Item status has no
    RETURNED member -- returns are tracked on OrderReturn, not the item.)
    """
    active = [s for s in item_statuses if s != OrderItem.Status.CANCELLED]
    if not active:
        return None
    least = min(active, key=lambda s: _ITEM_STATUS_RANK[s])
    return _ITEM_TO_ORDER_STATUS[least]


class OrderService:
    @staticmethod
    def create_order(cart_id, buyer_id, shipping_address, payment_method):
        try:
            with session_scope() as session:
                cart = (
                    session.query(Cart)
                    .options(db.joinedload(Cart.items).joinedload(CartItem.product))
                    .get(cart_id)
                )

                if not cart:
                    raise NotFoundError("Cart not found")
                if cart.buyer_id != buyer_id:
                    raise ForbiddenError("Cart does not belong to user")
                if not cart.items:
                    raise ValidationError("Cannot create order from empty cart")

                # Validate shipping address
                shipping_normalized = normalize_shipping_address(shipping_address)

                # Create single order for buyer
                # Note: This method is deprecated in favor of CartService.checkout_cart()
                # Keeping for backward compatibility but should use checkout_cart for full totals
                order = Order(
                    buyer_id=buyer_id,
                    subtotal=cart.subtotal(),
                    status=OrderStatus.PENDING_PAYMENT,  # Use explicit status
                    # TODO: Calculate shipping_fee, tax, discount, total here
                    # For now, these will be null and should be calculated
                )
                stamp_business_order(session, order, buyer_id)
                session.add(order)
                session.flush()

                # Create shipping address
                shipping_address_obj = ShippingAddress(
                    order_id=order.id,
                    **shipping_address_to_model_kwargs(shipping_normalized),
                )
                session.add(shipping_address_obj)

                # Create order items for each product
                for item in cart.items:
                    snap_name, snap_image = product_snapshot(item.product)
                    order_item = OrderItem(
                        order_id=order.id,
                        product_id=item.product_id,
                        variant_id=item.variant_id,
                        seller_id=item.product.seller_id,  # Critical - track seller
                        quantity=item.quantity,
                        price=item.product_price,
                        product_name=snap_name,
                        product_image_url=snap_image,
                        status=OrderItem.Status.PENDING,
                    )
                    session.add(order_item)
                    # Explicitly add to order's items collection
                    order.items.append(order_item)

                # Commit changes to ensure items are persisted
                session.commit()

                order.order_number = order.generate_order_number()
                cart.clear_cart()
                return order
        except SQLAlchemyError as e:
            logger.error(f"Database error creating order: {str(e)}")
            raise APIError("Failed to create order", 500)

    @staticmethod
    def begin_unpaid_fulfilment(order_id: str) -> bool:
        """Start fulfilling an order that has NOT been paid yet.

        Under PAYMENT_MODE=handover the buyer pays at the door, so everything
        the escrow flow does on payment completion -- reduce stock, open the
        seller-acceptance windows, and dispatch the delivery -- has to happen
        at order placement instead, because the seller fulfils and a rider
        delivers *before* any money moves. The money-specific side effects
        (the gateway receipt, the wallet) do not belong here; they run at
        handover (PaymentService.complete_handover_payment).

        Idempotent: it only acts on a freshly placed order and returns False
        if the order is already being fulfilled, so a retry or a double submit
        cannot reduce stock or open windows twice.

        Mirrors PaymentService.complete_payment's non-payment side effects and
        reuses its helpers so the two cannot drift.
        """
        from app.payments.services import PaymentService
        from app.delivery_pricing.dispatch import mark_paid

        item_specs = []
        order_id_for_dispatch = None
        needs_dispatch = False

        with session_scope() as session:
            order = session.query(Order).with_for_update().get(order_id)
            if not order:
                logger.warning("begin_unpaid_fulfilment: order %s not found", order_id)
                return False

            # Only a freshly placed order. Anything past PENDING_PAYMENT has
            # already begun (or finished) fulfilment -- re-running would reduce
            # stock and open seller windows a second time.
            if order.status not in (
                OrderStatus.PENDING_PAYMENT,
                OrderStatus.PENDING,
            ):
                return False

            order.status = OrderStatus.READY_FOR_DELIVERY
            if not order.order_number:
                order.order_number = order.generate_order_number()

            for item in order.items:
                if item.status == OrderItem.Status.PENDING:
                    item.status = OrderItem.Status.PROCESSING

            ProductService.reduce_inventory_for_order(order.items)

            # Placement is the commitment in this model (the seller packs and a
            # rider carries it before payment), so the basket is emptied and the
            # chat offer spent here rather than at payment -- the same two acts
            # the escrow flow performs in complete_payment, just at the moment
            # the order becomes firm.
            PaymentService._clear_purchased_items_from_cart(session, order)
            PaymentService._spend_chat_discount(session, order)

            session.flush()

            # "Cleared to dispatch." In handover mode the delivery's PAID state
            # means the order is firm and may be carried, not that money has
            # arrived -- the money arrives at the door. Reuses mark_paid so the
            # QUOTED->PAID transition and its idempotency stay in one place.
            delivery = mark_paid(session, order_id) if order_id else None
            needs_dispatch = delivery is not None
            order_id_for_dispatch = order_id

            item_specs = [
                (item.id, item.seller_id, item.quantity, item.product_id)
                for item in order.items
                if item.seller_id
            ]

        # Outside the transaction: these call another company over the network
        # (dispatch) or open independent per-item windows, exactly as the
        # escrow completion does.
        if needs_dispatch:
            PaymentService._dispatch_delivery(order_id_for_dispatch)

        PaymentService._open_seller_windows(item_specs)
        return True

    @staticmethod
    def create_order_from_checkout_snapshot(
        session, snapshot: Dict[str, Any], buyer_id: int
    ) -> Order:
        """Build the Order + OrderItems from a payment-first checkout
        snapshot, called from within the same transaction that just marked
        the payment COMPLETED (see PaymentService.complete_checkout_payment).
        Payment is already captured by the time this runs -- unlike
        create_order/checkout_cart's PENDING_PAYMENT start, the order and
        its items start straight at the "paid" state."""
        order = Order(
            buyer_id=buyer_id,
            status=OrderStatus.READY_FOR_DELIVERY,
            subtotal=snapshot["subtotal"],
            shipping_fee=snapshot["shipping_fee"],
            service_fee=snapshot.get("service_fee"),
            reliability_fee_opted_in=snapshot.get("reliability_fee_opted_in", False),
            reliability_fee_estimate=snapshot.get("reliability_fee_estimate"),
            total=snapshot["total"],
        )
        stamp_business_order(session, order, buyer_id)
        session.add(order)
        session.flush()

        shipping_address_obj = ShippingAddress(
            order_id=order.id,
            **shipping_address_to_model_kwargs(snapshot["shipping_address"]),
        )
        session.add(shipping_address_obj)

        # 10.1: best-effort Area resolution for DeliveryRun eligibility --
        # see MarketService.resolve_area_for_coordinates and
        # ShippingAddress.area_id's own docstring for why this is
        # best-effort rather than required.
        from app.markets.services import MarketService

        area = MarketService.resolve_area_for_coordinates(
            session,
            shipping_address_obj.latitude,
            shipping_address_obj.longitude,
        )
        if area:
            shipping_address_obj.area_id = area.id

        # 6: one preference per order, set at checkout, stamped onto every
        # item -- see FulfilmentPreference's docstring for why it's stored
        # per-item rather than requiring a join back to Order later. Falls
        # back to AUTO for a missing/unrecognised value rather than
        # rejecting the whole checkout over it.
        try:
            fulfilment_preference = FulfilmentPreference(
                snapshot.get("fulfilment_preference", FulfilmentPreference.AUTO.value)
            )
        except ValueError:
            fulfilment_preference = FulfilmentPreference.AUTO

        for item in snapshot["items"]:
            # The payment-first snapshot is written before the order exists and
            # does not carry these, so they are read now. That is still before
            # the buyer can see the order, and the product cannot have changed
            # between paying and this line running.
            product = session.query(Product).get(item["product_id"])
            snap_name, snap_image = product_snapshot(product)
            order_item = OrderItem(
                order_id=order.id,
                product_id=item["product_id"],
                variant_id=item.get("variant_id"),
                seller_id=item["seller_id"],
                quantity=item["quantity"],
                price=item["price"],
                product_name=snap_name,
                product_image_url=snap_image,
                status=OrderItem.Status.PROCESSING,
                fulfilment_preference=fulfilment_preference,
            )
            session.add(order_item)
            order.items.append(order_item)

        session.flush()
        order.order_number = order.generate_order_number()
        session.flush()

        OrderEventService.emit(
            session,
            order_id=order.id,
            event_type=OrderEventType.ORDER_CREATED,
            actor_type=ActorType.BUYER,
            actor_id=str(buyer_id),
            metadata={"item_count": len(snapshot["items"]), "total": order.total},
        )

        return order

    @staticmethod
    def _get_geocoordinates(address_dict):
        """Backward-compatible wrapper around shared geocoding helper."""
        from app.orders.shipping import geocode_address

        return geocode_address(address_dict)

    @staticmethod
    def get_buyer_pending_action_count(buyer_id) -> int:
        """How many order items are waiting on this buyer to decide.

        Deliberately counts only AWAITING_BUYER_APPROVAL -- a material
        substitution that the buyer's ASK preference says cannot be committed
        without them (6.1). That is the one state where the order genuinely
        cannot move until the buyer does something.

        It is *not* a count of ongoing orders. A badge means "act on this", and
        an order that is simply in transit needs nothing; a number that never
        clears teaches people to ignore badges, including the ones that matter.
        Same reasoning as get_pending_action_count on the seller side, and the
        same shape: one indexed COUNT, because a badge gets polled.
        """
        from app.fulfilment.models import (
            FulfilmentAllocation,
            FulfilmentAllocationStatus,
        )

        with read_scope() as session:
            return (
                session.query(db.func.count(FulfilmentAllocation.id))
                .join(OrderItem, OrderItem.id == FulfilmentAllocation.order_item_id)
                .join(Order, Order.id == OrderItem.order_id)
                .filter(
                    Order.buyer_id == buyer_id,
                    FulfilmentAllocation.status
                    == FulfilmentAllocationStatus.AWAITING_BUYER_APPROVAL,
                )
                .scalar()
                or 0
            )

    @staticmethod
    def get_user_orders(user_id, is_business=None):
        """For buyers - shows complete orders with all items.

        read_scope, not session_scope: session_scope commits on exit, and a
        commit expires every instance it loaded. These Orders are returned to a
        route that then serialises them, so each one re-SELECTed itself -- seven
        orders meant seven extra queries, entirely at serialise time and
        invisible from inside the service.
        """
        with read_scope() as session:
            return (
                session.query(Order)
                .options(
                    db.joinedload(Order.items)
                    .joinedload(OrderItem.product)
                    .joinedload(Product.images)
                    .joinedload(ProductImage.media),
                    db.joinedload(Order.items).joinedload(OrderItem.seller),
                    # OrderSchema dumps shipping_address_dict, which walks this
                    # relationship -- without it that's one SELECT per order at
                    # serialise time.
                    db.joinedload(Order.shipping_address),
                )
                .filter_by(buyer_id=user_id)
                .filter(
                    # None: every order, as before. True/False: business only
                    # or consumer only (Markt Business order lists).
                    Order.is_business.is_(is_business)
                    if is_business is not None
                    else True
                )
                .order_by(Order.created_at.desc())
                .all()
            )

    @staticmethod
    def get_order(order_id):
        # read_scope for the same reason as get_user_orders: the caller
        # serialises what we return, after this scope has exited.
        with read_scope() as session:
            return (
                session.query(Order)
                .options(
                    db.joinedload(Order.items)
                    .joinedload(OrderItem.product)
                    .joinedload(Product.images)
                    .joinedload(ProductImage.media),
                    db.joinedload(Order.items).joinedload(OrderItem.seller),
                    db.joinedload(Order.items).joinedload(OrderItem.variant),
                    db.joinedload(Order.payments),
                    db.joinedload(Order.shipping_address),
                )
                .get(order_id)
            )

    @staticmethod
    def get_order_events(order_id: str, buyer_id: int) -> List["OrderEvent"]:
        """14.2/15: buyer-facing fulfilment history for one order --
        "the buyer can inspect fulfilment history (who fulfilled, why a
        substitution happened), sourced from the event log." Deliberately
        NOT filtered down to a "customer-friendly" subset -- 15's
        notify/don't-notify distinction is about proactive notifications,
        not what's inspectable on request; the full chronological history
        (including a first seller's decline before a reroute succeeded)
        is exactly the transparency this is for."""
        from .events import OrderEvent

        with session_scope() as session:
            order = session.query(Order).filter_by(id=order_id).first()
            if not order:
                raise NotFoundError("Order not found")
            if order.buyer_id != buyer_id:
                raise ForbiddenError("You can only view your own order's history")

            return (
                session.query(OrderEvent)
                .filter_by(order_id=order_id)
                .order_by(OrderEvent.created_at.asc())
                .all()
            )

    @staticmethod
    def process_payment(order_id, payment_data):
        """
        DEPRECATED: This method is deprecated. Use PaymentService.create_payment() instead.

        This method was a mock implementation. For real payment processing,
        use PaymentService.create_payment() and PaymentService.process_payment().

        Kept for backward compatibility but will redirect to PaymentService.
        """
        from app.payments.services import PaymentService

        # Get order to determine amount
        order = OrderService.get_order(order_id)
        if not order:
            raise NotFoundError("Order not found")

        # Use PaymentService instead
        payment = PaymentService.create_payment(
            order_id=order_id,
            amount=order.total
            or order.subtotal,  # Fallback to subtotal if total not set
            currency="NGN",
            method=payment_data.get("method", "card"),
            metadata=payment_data.get("metadata"),
        )

        # If payment_data has processing info, process it
        if payment_data.get("authorization_code") or payment_data.get("bank"):
            payment = PaymentService.process_payment(payment.id, payment_data)

        return payment

    @staticmethod
    def update_order_status(order_id, new_status):
        with session_scope() as session:
            order = session.query(Order).get(order_id)
            if not order:
                raise NotFoundError("Order not found")

            old_status = order.status
            order.status = new_status

            # Queue async real-time event (non-blocking)
            try:
                from app.realtime.event_manager import EventManager

                EventManager.emit_to_order(
                    order_id,
                    "order_status_changed",
                    {
                        "order_id": order_id,
                        "user_id": order.buyer.user_id if order.buyer else None,
                        "status": new_status.value,
                        "old_status": old_status.value if old_status else None,
                        "metadata": {
                            "order_number": order.order_number,
                            "total": order.total,
                        },
                    },
                )
            except Exception as e:
                logger.warning(f"Failed to queue order_status_changed event: {e}")

            # Read these while the session is open: session_scope commits on
            # exit and expires every instance, so `order.buyer` afterwards is
            # a fresh query at best.
            notify_user_id = order.buyer.user_id if order.buyer else None
            notify_order_number = order.order_number

        # Post-commit: tell the buyer where their order has got to.
        if old_status != new_status:
            OrderService._notify_status_change(
                order_id, notify_user_id, notify_order_number, new_status
            )

        # Post-commit: gamification points (award on delivery, reverse on
        # cancel/return of a previously-delivered order).
        if new_status == OrderStatus.DELIVERED and old_status != OrderStatus.DELIVERED:
            OrderService._emit_gam_order_completed(order_id)
        elif (
            new_status
            in (OrderStatus.CANCELLED, OrderStatus.RETURNED, OrderStatus.FAILED)
            and old_status == OrderStatus.DELIVERED
        ):
            OrderService._emit_gam_order_reversed(order_id)

        return order

    @staticmethod
    def _recompute_order_status(order_id):
        """Roll the order-level status up from its items (#5) after an item
        advances, and let update_order_status fan out the realtime event and
        buyer notification -- which is also what closes the #4 gap where a
        seller marking an item SHIPPED never reached the buyer.

        Only ever runs while the order is in the paid fulfilment band
        (ROLLABLE_ORDER_STATUSES); pre-payment and terminal states are owned by
        other paths. DELIVERED is deliberately not applied here -- it carries
        settlement/gamification side effects and is driven solely by the
        buyer/rider POD confirmation, so the rollup stops at SHIPPED.
        """
        with session_scope() as session:
            order = (
                session.query(Order).options(db.joinedload(Order.items)).get(order_id)
            )
            if not order or order.status not in ROLLABLE_ORDER_STATUSES:
                return

            target = roll_up_order_status([item.status for item in order.items])
            if (
                target is None
                or target == order.status
                or target == OrderStatus.DELIVERED
            ):
                return

        # Post-commit: update_order_status opens its own session scope and
        # drives the realtime event + buyer notification off the transition.
        OrderService.update_order_status(order_id, target)

    # The statuses worth an email. A buyer who has paid hears nothing at all
    # until the thing arrives -- no "it is packed", no "a rider has it" --
    # which is the stretch of the order they are most anxious about and the
    # one that generates "where is my order" messages.
    #
    # Cancelled, returned and failed are left out on purpose: they have their
    # own notification types (ORDER_CANCELLED, REFUND_ISSUED) emitted from the
    # paths that know *why*, and two emails about one cancellation is worse
    # than one.
    _NOTIFIED_STATUSES = (
        OrderStatus.READY_FOR_DELIVERY,
        OrderStatus.SHIPPED,
        OrderStatus.DELIVERED,
    )

    @staticmethod
    def _notify_status_change(order_id, user_id, order_number, new_status):
        if not user_id or new_status not in OrderService._NOTIFIED_STATUSES:
            return
        try:
            from app.notifications.services import NotificationService
            from app.notifications.models import NotificationType

            NotificationService.create_notification(
                user_id=user_id,
                notification_type=NotificationType.ORDER_UPDATE,
                reference_type="order",
                reference_id=order_id,
                metadata_={
                    "order_id": order_id,
                    "order_number": order_number,
                    "status": new_status.value,
                },
            )
        except Exception as e:  # never let a notification break the order
            logger.warning(f"Failed to notify status change for {order_id}: {e}")

    @staticmethod
    def _emit_gam_order_completed(order_id):
        try:
            from app.signals import order_completed

            order_completed.send("orders", order_id=order_id)
        except Exception as e:  # never let gamification break order flow
            logger.warning(f"gamification order_completed emit failed: {e}")

    @staticmethod
    def _emit_gam_order_reversed(order_id):
        try:
            from app.signals import order_reversed

            order_reversed.send("orders", order_id=order_id)
        except Exception as e:
            logger.warning(f"gamification order_reversed emit failed: {e}")

    @staticmethod
    def _get_completed_payment_amount(order: Order) -> float:
        """The amount actually captured for this order. Includes
        PARTIALLY_REFUNDED, not just COMPLETED -- Payment.amount is never
        mutated by a refund (only Payment.status changes; see
        refund_unresolved_item), so a payment that's already had one
        partial refund applied still represents the same captured amount
        it always did. Without this, a second refund against the same
        order (whole-order cancel after a per-item refund, or two
        per-item refunds) would see captured=0 and skip the invariant
        entirely."""
        for payment in order.payments or []:
            if payment.status in (
                PaymentStatus.COMPLETED,
                PaymentStatus.PARTIALLY_REFUNDED,
            ):
                return payment.amount
        return 0.0

    @staticmethod
    def _get_total_refunded(session, order: Order) -> float:
        """Sum of every wallet refund already issued against this order or
        any of its items (see refund_unresolved_item) -- needed so the
        invariant below is cumulative, not just "does this one refund fit,"
        now that an order can be refunded more than once (whole-order
        cancel/return, plus per-item ASK-timeout refunds)."""
        from app.wallet.models import WalletEntry, WalletEntryType, WalletReferenceType

        reference_ids = [order.id] + [item.id for item in order.items or []]
        reference_ids = [str(ref_id) for ref_id in reference_ids]
        total = (
            session.query(db.func.coalesce(db.func.sum(WalletEntry.amount), 0.0))
            .filter(
                WalletEntry.reference_type == WalletReferenceType.ORDER_REFUND,
                WalletEntry.reference_id.in_(reference_ids),
                WalletEntry.entry_type == WalletEntryType.CREDIT,
            )
            .scalar()
        )
        return float(total or 0.0)

    @staticmethod
    def _assert_refund_within_captured(
        order: Order, refund_amount: float, session=None
    ) -> None:
        """Escrow invariant: cumulative refunds can never exceed what was
        actually captured. `session` is optional (existing callers that
        only ever refund an order once didn't need it) -- pass it whenever
        the order could plausibly already have a prior refund against it,
        so already-refunded amounts are accounted for rather than silently
        allowed to stack past the captured total."""
        captured = OrderService._get_completed_payment_amount(order)
        if not captured:
            return
        already_refunded = (
            OrderService._get_total_refunded(session, order) if session else 0.0
        )
        if already_refunded + refund_amount > captured + 0.01:
            raise ValidationError(
                f"Refund amount {refund_amount} (already refunded "
                f"{already_refunded}) exceeds captured payment amount "
                f"{captured} for order {order.id}"
            )

    @staticmethod
    def cancel_order(order_id: str, buyer_id: int, reason: Optional[str] = None):
        """Cancel an order on behalf of the buyer."""
        from app.wallet.services import WalletService

        paid_amount = 0.0
        buyer_user_id = None
        order_items = []

        with session_scope() as session:
            order = (
                session.query(Order)
                .options(
                    db.joinedload(Order.items),
                    db.joinedload(Order.payments),
                    db.joinedload(Order.buyer),
                )
                .get(order_id)
            )

            if not order:
                raise NotFoundError("Order not found")
            if order.buyer_id != buyer_id:
                raise ForbiddenError("You can only cancel your own orders")
            if order.status == OrderStatus.CANCELLED:
                raise ConflictError("Order is already cancelled")
            if order.status not in BUYER_CANCELLABLE_STATUSES:
                raise ValidationError(
                    f"Order in status '{order.status.value}' cannot be cancelled"
                )

            # Before anything is mutated: if the parcel is already with a
            # rider this raises, and the order must be left exactly as it
            # was. A delivery fee refunded for a journey somebody actually
            # made is money we do not get back.
            from app.delivery_pricing.dispatch import cancel_for_order

            cancel_for_order(session, order_id)

            captured_amount = OrderService._get_completed_payment_amount(order)
            # Only refund what hasn't already gone out -- an item may have
            # been refunded on its own earlier (see refund_unresolved_item,
            # 11.8/9.1) before the buyer cancels the rest of the order.
            already_refunded = OrderService._get_total_refunded(session, order)
            paid_amount = round(max(captured_amount - already_refunded, 0.0), 2)
            buyer_user_id = order.buyer.user_id if order.buyer else None
            order_items = list(order.items)

            order.status = OrderStatus.CANCELLED
            order.cancelled_at = datetime.utcnow()
            order.cancel_reason = reason

            for item in order.items:
                if item.status != OrderItem.Status.CANCELLED:
                    item.status = OrderItem.Status.CANCELLED

            if paid_amount > 0:
                OrderService._assert_refund_within_captured(
                    order, paid_amount, session=session
                )
            for payment in order.payments:
                if payment.status in (
                    PaymentStatus.COMPLETED,
                    PaymentStatus.PARTIALLY_REFUNDED,
                ):
                    payment.transition_to(PaymentStatus.REFUNDED)

            OrderEventService.emit(
                session,
                order_id=order_id,
                event_type=OrderEventType.ORDER_CANCELLED,
                actor_type=ActorType.BUYER,
                actor_id=str(buyer_id),
                metadata={"reason": reason, "refund_amount": paid_amount},
            )

            session.flush()

        if paid_amount > 0:
            ProductService.restore_inventory_for_order(order_items)
            if buyer_user_id:
                WalletService.refund_order_to_wallet(
                    buyer_user_id, order_id, paid_amount
                )

        if buyer_user_id:
            try:
                NotificationService.create_notification(
                    user_id=buyer_user_id,
                    notification_type=NotificationType.ORDER_CANCELLED,
                    reference_type="order",
                    reference_id=order_id,
                    metadata_={"order_id": order_id},
                )
                if paid_amount > 0:
                    NotificationService.create_notification(
                        user_id=buyer_user_id,
                        notification_type=NotificationType.REFUND_ISSUED,
                        reference_type="order",
                        reference_id=order_id,
                        metadata_={
                            "message": (
                                f"₦{paid_amount:.2f} was refunded to your "
                                "wallet for a cancelled order."
                            )
                        },
                    )
            except Exception:
                logger.exception(
                    "Failed to notify buyer of order %s cancellation/refund",
                    order_id,
                )

        try:
            from app.realtime.event_manager import EventManager

            EventManager.emit_to_order(
                order_id,
                "order_status_changed",
                {
                    "order_id": order_id,
                    "user_id": buyer_user_id,
                    "status": OrderStatus.CANCELLED.value,
                    "metadata": {"cancel_reason": reason},
                },
            )
        except Exception as e:
            logger.warning(f"Failed to queue order_status_changed event: {e}")

        return OrderService.get_order(order_id)

    @staticmethod
    def track_order(order_id: str, user_id: str) -> Dict[str, Any]:
        """Return order tracking timeline for buyer or participating seller."""
        from app.deliveries.models import DeliveryOrderAssignment, AssignmentStatus

        with session_scope() as session:
            order = (
                session.query(Order)
                .options(
                    db.joinedload(Order.items).joinedload(OrderItem.seller),
                    db.joinedload(Order.shipping_address),
                    db.joinedload(Order.shipments),
                    db.joinedload(Order.payments),
                    db.joinedload(Order.buyer),
                )
                .get(order_id)
            )

            if not order:
                raise NotFoundError("Order not found")

            is_buyer = order.buyer and order.buyer.user_id == user_id
            is_seller = any(
                item.seller and item.seller.user_id == user_id for item in order.items
            )
            if not is_buyer and not is_seller:
                raise ForbiddenError("You do not have access to track this order")

            assignment = (
                session.query(DeliveryOrderAssignment)
                .filter_by(order_id=order_id)
                .order_by(DeliveryOrderAssignment.assigned_at.desc())
                .first()
            )

            latest_payment = None
            for payment in sorted(
                order.payments or [], key=lambda p: p.created_at or datetime.min
            ):
                if payment.status == PaymentStatus.COMPLETED:
                    latest_payment = payment

            timeline = [
                {
                    "status": "created",
                    "label": "Order placed",
                    "timestamp": (
                        order.created_at.isoformat() if order.created_at else None
                    ),
                }
            ]
            if latest_payment and latest_payment.paid_at:
                timeline.append(
                    {
                        "status": "paid",
                        "label": "Payment confirmed",
                        "timestamp": latest_payment.paid_at.isoformat(),
                    }
                )
            if order.cancelled_at:
                timeline.append(
                    {
                        "status": "cancelled",
                        "label": "Order cancelled",
                        "timestamp": order.cancelled_at.isoformat(),
                    }
                )
            elif order.status == OrderStatus.DELIVERED:
                timeline.append(
                    {
                        "status": "delivered",
                        "label": "Delivered",
                        "timestamp": (
                            order.updated_at.isoformat() if order.updated_at else None
                        ),
                    }
                )

            shipment = order.shipments[0] if order.shipments else None
            delivery_info = None
            if assignment and assignment.status == AssignmentStatus.ACCEPTED:
                # Who is bringing it, not just that somebody is.
                #
                # This was an assignment id and a status string, so the
                # buyer's tracking screen could say "picked up" and nothing
                # else -- no name, no face, and no way to reach the one
                # person who is about to knock on their door. The rider has
                # had the buyer's name and number since assignments carried
                # parties; this is the other half of that.
                #
                # The number is the rider's real one, for the same reason
                # the rider gets the buyer's real one: masking both through
                # a proxy is the right end state and needs a telephony
                # provider we do not have yet.
                rider = assignment.delivery_user
                delivery_info = {
                    "assignment_id": assignment.assignment_id,
                    "status": assignment.status.value,
                    "logistical_status": (
                        assignment.logistical_status.value
                        if assignment.logistical_status
                        else None
                    ),
                    "assigned_at": (
                        assignment.assigned_at.isoformat()
                        if assignment.assigned_at
                        else None
                    ),
                    "rider": (
                        {
                            "name": rider.name,
                            "phone_number": rider.phone_number,
                            "profile_picture": rider.profile_picture,
                            "vehicle_type": (
                                rider.vehicle_type.value if rider.vehicle_type else None
                            ),
                            "rating": rider.rating,
                        }
                        if rider
                        else None
                    ),
                }

            return {
                "order_id": order.id,
                "order_number": order.order_number,
                "status": order.status.value,
                "timeline": timeline,
                "shipping_address": order.shipping_address_dict,
                "items": [
                    {
                        "id": item.id,
                        "product_id": item.product_id,
                        "quantity": item.quantity,
                        "status": item.status.value,
                        "seller_id": item.seller_id,
                    }
                    for item in order.items
                ],
                "shipment": (
                    {
                        "carrier": shipment.carrier,
                        "tracking_number": shipment.tracking_number,
                        "tracking_url": shipment.tracking_url,
                        "status": shipment.status,
                        "shipped_at": (
                            shipment.shipped_at.isoformat()
                            if shipment and shipment.shipped_at
                            else None
                        ),
                        "delivered_at": (
                            shipment.delivered_at.isoformat()
                            if shipment and shipment.delivered_at
                            else None
                        ),
                    }
                    if shipment
                    else None
                ),
                "delivery": delivery_info,
            }

    @staticmethod
    def request_return(order_id: str, buyer_id: int, reason: str) -> OrderReturn:
        """Buyer requests a return for a shipped or delivered order."""
        if not reason or not reason.strip():
            raise ValidationError("Return reason is required")

        with session_scope() as session:
            order = (
                session.query(Order).options(db.joinedload(Order.items)).get(order_id)
            )
            if not order:
                raise NotFoundError("Order not found")
            if order.buyer_id != buyer_id:
                raise ForbiddenError("You can only request returns for your own orders")
            if order.status not in RETURNABLE_ORDER_STATUSES:
                raise ValidationError(
                    f"Returns are not available for orders in '{order.status.value}' status"
                )

            existing = (
                session.query(OrderReturn)
                .filter(
                    OrderReturn.order_id == order_id,
                    OrderReturn.status.in_(
                        [OrderReturnStatus.REQUESTED, OrderReturnStatus.APPROVED]
                    ),
                )
                .first()
            )
            if existing:
                raise ConflictError("A return request is already open for this order")

            paid_amount = OrderService._get_completed_payment_amount(order)
            order_return = OrderReturn(
                order_id=order_id,
                buyer_id=buyer_id,
                reason=reason.strip(),
                status=OrderReturnStatus.REQUESTED,
                refund_amount=paid_amount if paid_amount > 0 else order.total,
            )
            session.add(order_return)
            session.flush()
            return order_return

    @staticmethod
    def approve_return(
        return_id: str, seller_id: int, seller_notes: Optional[str] = None
    ):
        """Seller approves a return and refunds the buyer to wallet."""
        from app.wallet.services import WalletService

        refund_amount = 0.0
        buyer_user_id = None
        order_id = None

        with session_scope() as session:
            order_return = (
                session.query(OrderReturn)
                .options(
                    db.joinedload(OrderReturn.order).joinedload(Order.items),
                    db.joinedload(OrderReturn.order).joinedload(Order.buyer),
                    db.joinedload(OrderReturn.order).joinedload(Order.payments),
                )
                .get(return_id)
            )
            if not order_return:
                raise NotFoundError("Return request not found")
            if order_return.status != OrderReturnStatus.REQUESTED:
                raise ConflictError("Return request is not pending approval")

            order = order_return.order
            is_seller = any(item.seller_id == seller_id for item in order.items)
            if not is_seller:
                raise ForbiddenError("Only a seller on this order can approve returns")

            refund_amount = (
                order_return.refund_amount
                or OrderService._get_completed_payment_amount(order)
            )
            if refund_amount <= 0:
                refund_amount = order.total or 0.0

            OrderService._assert_refund_within_captured(
                order, refund_amount, session=session
            )

            buyer_user_id = order.buyer.user_id if order.buyer else None
            order_id = order.id

            order_return.status = OrderReturnStatus.REFUNDED
            order_return.seller_notes = seller_notes
            order.status = OrderStatus.RETURNED

            for item in order.items:
                if item.status != OrderItem.Status.CANCELLED:
                    item.status = OrderItem.Status.CANCELLED

            for payment in order.payments or []:
                if payment.status in (
                    PaymentStatus.COMPLETED,
                    PaymentStatus.PARTIALLY_REFUNDED,
                ):
                    payment.transition_to(PaymentStatus.REFUNDED)

            session.flush()

        if refund_amount > 0 and buyer_user_id:
            from app.wallet.models import WalletReferenceType

            WalletService.credit(
                buyer_user_id,
                refund_amount,
                WalletReferenceType.ORDER_REFUND,
                return_id,
                description=f"Return refund for order {order_id}",
                idempotency_key=f"return-refund:{return_id}",
            )
            try:
                NotificationService.create_notification(
                    user_id=buyer_user_id,
                    notification_type=NotificationType.REFUND_ISSUED,
                    reference_type="order",
                    reference_id=order_id,
                    metadata_={
                        "message": (
                            f"₦{refund_amount:.2f} was refunded to your "
                            "wallet for your approved return."
                        )
                    },
                )
            except Exception:
                logger.exception(
                    "Failed to notify buyer of return refund for order %s", order_id
                )

        # Post-commit: claw back any gamification points earned on this order.
        if order_id:
            OrderService._emit_gam_order_reversed(order_id)

        return order_return

    @staticmethod
    def refund_unresolved_item(
        order_item_id: int, reason: Optional[str] = None
    ) -> Optional["WalletEntry"]:
        """11.8 / 9.1: refund a single item that couldn't be fulfilled,
        without touching the rest of the order -- distinct from
        cancel_order (whole order, buyer-initiated) and approve_return
        (whole order, post-delivery). Today's only caller is the ASK
        timeout worker (app.fulfilment.tasks.expire_stale_buyer_approvals,
        9.1's "remove the unresolved item and adjust/refund" MVP policy),
        but this is a standalone reusable primitive -- flagged as needed
        back in Phase 4, genuinely blocked until an item-level "couldn't
        be fulfilled" outcome existed to call it from.

        Idempotent: a no-op (returns None) if the item is already
        CANCELLED -- safe to call more than once for the same item.

        Simplification, flagged: always marks the order's payment(s)
        PARTIALLY_REFUNDED, even in the edge case where this happens to be
        the order's only remaining un-refunded item (which would really be
        a full refund). Detecting that would mean summing every other
        item's own state here; not worth it for a label that doesn't
        change the actual money movement -- cancel_order still correctly
        finishes the job (-> REFUNDED) if the buyer goes on to cancel the
        rest of the order.
        """
        from app.wallet.services import WalletService

        refund_amount = 0.0
        buyer_user_id = None

        with session_scope() as session:
            order_item = (
                session.query(OrderItem)
                .options(
                    db.joinedload(OrderItem.order).joinedload(Order.payments),
                    db.joinedload(OrderItem.order).joinedload(Order.buyer),
                    db.joinedload(OrderItem.order).joinedload(Order.items),
                )
                .get(order_item_id)
            )
            if not order_item:
                raise NotFoundError("Order item not found")

            if order_item.status == OrderItem.Status.CANCELLED:
                return None

            order = order_item.order
            refund_amount = round(
                (order_item.price or 0) * (order_item.quantity or 0), 2
            )

            if refund_amount > 0:
                OrderService._assert_refund_within_captured(
                    order, refund_amount, session=session
                )

            order_item.transition_to(OrderItem.Status.CANCELLED)

            for payment in order.payments or []:
                if payment.status in (
                    PaymentStatus.COMPLETED,
                    PaymentStatus.PARTIALLY_REFUNDED,
                ):
                    payment.transition_to(PaymentStatus.PARTIALLY_REFUNDED)

            buyer_user_id = order.buyer.user_id if order.buyer else None

            OrderEventService.emit(
                session,
                order_id=order.id,
                order_item_id=order_item_id,
                event_type=OrderEventType.ITEM_REFUNDED,
                actor_type=ActorType.SYSTEM,
                metadata={
                    "reason": reason,
                    # float(), not the Decimal itself: event_metadata is JSONB
                    # and json.dumps cannot serialise Decimal. Since
                    # order_item.price became NUMERIC(12,2) this raised
                    # "Object of type Decimal is not JSON serializable" and
                    # took down every refund, for every caller.
                    "refund_amount": money_to_float(refund_amount),
                },
                idempotency_key=f"event:item_refunded:{order_item_id}",
            )

            session.flush()

        if refund_amount > 0 and buyer_user_id:
            entry = WalletService.refund_order_item_to_wallet(
                buyer_user_id, order_item_id, refund_amount, reason=reason
            )
            try:
                NotificationService.create_notification(
                    user_id=buyer_user_id,
                    notification_type=NotificationType.REFUND_ISSUED,
                    reference_type="order_item",
                    reference_id=str(order_item_id),
                    metadata_={
                        "message": (
                            f"₦{refund_amount:.2f} was refunded to your "
                            "wallet for an item that couldn't be fulfilled."
                        )
                    },
                )
            except Exception:
                logger.exception(
                    "Failed to notify buyer of item %s refund", order_item_id
                )
            return entry
        return None

    @staticmethod
    def refund_partial_quantity(
        order_item_id: int,
        new_quantity: int,
        shortfall_ref: str,
        reason: Optional[str] = None,
    ) -> Optional["WalletEntry"]:
        """5.1/5.2: accept a partial fulfilment -- reduce
        OrderItem.quantity down to what was actually secured
        (`new_quantity`) and refund the buyer for the difference,
        WITHOUT cancelling the item (distinct from refund_unresolved_item,
        which is whole-item). Only caller today is
        ReroutingService.attempt_reroute's give-up branch, when
        OrderItem.allow_partial_quantity is True and at least one
        allocation for the item is still active.

        `shortfall_ref` discriminates the wallet idempotency key from
        refund_order_item_to_wallet's own `refund:item:{id}` key (which
        assumes at most one refund ever happens per item -- true for a
        full cancellation, not true here, since the same item could face
        more than one shortfall over its lifetime as different
        allocations fail). Pass something that uniquely and
        deterministically identifies THIS shortfall event -- the failed
        allocation's own id is the natural choice, see attempt_reroute --
        so a retry of the same event doesn't double-credit.

        No-op (returns None) if new_quantity >= the item's current
        quantity -- nothing to refund, and this never raises quantity
        back up.
        """
        from app.wallet.models import WalletReferenceType
        from app.wallet.services import WalletService

        refund_amount = 0.0
        buyer_user_id = None
        dropped_quantity = 0

        with session_scope() as session:
            order_item = (
                session.query(OrderItem)
                .options(
                    db.joinedload(OrderItem.order).joinedload(Order.payments),
                    db.joinedload(OrderItem.order).joinedload(Order.buyer),
                )
                .get(order_item_id)
            )
            if not order_item:
                raise NotFoundError("Order item not found")

            if new_quantity >= (order_item.quantity or 0):
                return None

            order = order_item.order
            dropped_quantity = order_item.quantity - new_quantity
            refund_amount = round((order_item.price or 0) * dropped_quantity, 2)

            if refund_amount > 0:
                OrderService._assert_refund_within_captured(
                    order, refund_amount, session=session
                )

            order_item.quantity = new_quantity

            for payment in order.payments or []:
                if payment.status in (
                    PaymentStatus.COMPLETED,
                    PaymentStatus.PARTIALLY_REFUNDED,
                ):
                    payment.transition_to(PaymentStatus.PARTIALLY_REFUNDED)

            buyer_user_id = order.buyer.user_id if order.buyer else None

            OrderEventService.emit(
                session,
                order_id=order.id,
                order_item_id=order_item_id,
                event_type=OrderEventType.ITEM_REFUNDED,
                actor_type=ActorType.SYSTEM,
                metadata={
                    "reason": reason,
                    "refund_amount": refund_amount,
                    "dropped_quantity": dropped_quantity,
                    "new_quantity": new_quantity,
                },
                idempotency_key=f"event:item_refunded:partial:{shortfall_ref}",
            )

            session.flush()

        if refund_amount > 0 and buyer_user_id:
            entry = WalletService.credit(
                buyer_user_id,
                refund_amount,
                WalletReferenceType.ORDER_REFUND,
                str(order_item_id),
                description=(
                    f"Partial refund for order item {order_item_id}: "
                    f"{dropped_quantity} unit(s) couldn't be fulfilled"
                    + (f" ({reason})" if reason else "")
                ),
                idempotency_key=f"refund:item:{order_item_id}:partial:{shortfall_ref}",
            )
            try:
                NotificationService.create_notification(
                    user_id=buyer_user_id,
                    notification_type=NotificationType.REFUND_ISSUED,
                    reference_type="order_item",
                    reference_id=str(order_item_id),
                    metadata_={
                        "message": (
                            f"We could only secure {new_quantity} of your "
                            f"requested {new_quantity + dropped_quantity} "
                            f"unit(s) for an item. ₦{refund_amount:.2f} was "
                            "refunded to your wallet for the rest."
                        )
                    },
                )
            except Exception:
                logger.exception(
                    "Failed to notify buyer of item %s partial refund",
                    order_item_id,
                )
            return entry
        return None

    @staticmethod
    def reject_return(
        return_id: str, seller_id: int, seller_notes: Optional[str] = None
    ):
        """Seller rejects a return request."""
        with session_scope() as session:
            order_return = (
                session.query(OrderReturn)
                .options(db.joinedload(OrderReturn.order).joinedload(Order.items))
                .get(return_id)
            )
            if not order_return:
                raise NotFoundError("Return request not found")
            if order_return.status != OrderReturnStatus.REQUESTED:
                raise ConflictError("Return request is not pending approval")

            is_seller = any(
                item.seller_id == seller_id for item in order_return.order.items
            )
            if not is_seller:
                raise ForbiddenError("Only a seller on this order can reject returns")

            order_return.status = OrderReturnStatus.REJECTED
            order_return.seller_notes = seller_notes
            session.flush()
            return order_return

    # TODO: Add order history tracking
    # TODO: Add refund processing


class SellerOrderService:
    # An order the buyer hasn't paid for isn't the seller's business yet.
    # Showing them means asking someone to commit stock against money that may
    # never arrive, and a seller "accepting" one implies a promise nobody has
    # paid to hold.
    UNPAID_ORDER_STATUSES = (
        OrderStatus.PENDING_PAYMENT,
        OrderStatus.PENDING,  # deprecated alias, still on older rows
        OrderStatus.FAILED,
    )

    @staticmethod
    def get_seller_orders(
        seller_id, status=None, page=1, per_page=20, is_business=None
    ):
        """For sellers - shows only their order items, on paid orders."""
        with session_scope() as session:
            base_query = (
                session.query(OrderItem)
                .join(Order, Order.id == OrderItem.order_id)
                .filter(OrderItem.seller_id == seller_id)
                .filter(Order.status.notin_(SellerOrderService.UNPAID_ORDER_STATUSES))
                .options(
                    db.joinedload(OrderItem.order).joinedload(Order.buyer),
                    db.joinedload(OrderItem.product)
                    .joinedload(Product.images)
                    .joinedload(ProductImage.media),
                    db.joinedload(OrderItem.variant),
                )
            )

            if status:
                base_query = base_query.filter_by(status=status)
            if is_business is not None:
                base_query = base_query.filter(Order.is_business.is_(is_business))

            paginator = Paginator(base_query, page=page, per_page=per_page)
            result = paginator.paginate({})

            return {
                "items": result["items"],
                "pagination": {
                    "page": result["page"],
                    "per_page": result["per_page"],
                    "total_items": result["total_items"],
                    "total_pages": result["total_pages"],
                },
            }

    @staticmethod
    def update_order_item_status(order_item_id, status, seller_id):
        order_id = None
        all_delivered = False
        cancelled_item_id = None
        cancelled_order_id = None

        with session_scope() as session:
            item = (
                session.query(OrderItem)
                .options(db.joinedload(OrderItem.seller))
                .filter_by(id=order_item_id, seller_id=seller_id)
                .first()
            )

            if not item:
                raise NotFoundError("Order item not found")

            # A seller may not declare their own delivery. DELIVERED sets
            # delivered_at, which starts the settlement hold that
            # WalletService.settle_eligible_order_items pays out on -- so this
            # endpoint let a seller release their own escrow with no proof that
            # anything arrived. Delivery is confirmed by the buyer or the rider
            # through the POD/QR flow (DeliveryService.confirm_order_qr_code,
            # DeliveryRunPodService), which is what sets DELIVERED legitimately.
            if status == OrderItem.Status.DELIVERED:
                raise ValidationError(
                    "Delivery is confirmed by the buyer or the delivery partner, "
                    "not by the seller. Mark the item shipped and it will move to "
                    "delivered once delivery is confirmed."
                )

            # Declining must give the money back. There was no CANCELLED
            # branch here at all -- no refund, no inventory restore, no
            # notification -- so a seller could decline an order the buyer had
            # already paid for and simply keep the money.
            #
            # Delegated rather than handled inline, because
            # refund_unresolved_item already does the whole job (refund, mark
            # the payment partially refunded, cancel the item) and is
            # idempotent. It no-ops on an already-CANCELLED item, so the
            # transition has to happen inside it, not before it.
            if status == OrderItem.Status.CANCELLED:
                cancelled_item_id = item.id
                cancelled_order_id = item.order_id
                order_id = item.order_id

            if cancelled_item_id is None:
                # transition_to raises ValueError on an illegal move. Left bare
                # it reached the generic handler and came back as a 500 -- a
                # seller trying to skip a step was told the server had broken.
                # It is a client error, and the message names both states.
                try:
                    item.transition_to(status)
                except ValueError as exc:
                    raise ValidationError(str(exc))

                order_id = item.order_id

            if status == OrderItem.Status.DELIVERED:
                order = session.query(Order).get(order_id)
                all_delivered = all(
                    i.status == OrderItem.Status.DELIVERED for i in order.items
                )

                # Starts the settlement hold (Phase 0: 12h) rather than
                # paying out immediately -- see
                # WalletService.settle_eligible_order_items.
                if item.delivered_at is None:
                    item.delivered_at = datetime.utcnow()

        # Post-commit: delegate order-level completion (status, realtime
        # event, gamification) to the single source of truth once every item
        # on the order is in, instead of setting order.status here too.
        if status == OrderItem.Status.DELIVERED and all_delivered:
            OrderService.update_order_status(order_id, OrderStatus.DELIVERED)

        if cancelled_item_id is not None:
            # Opens its own scope, so it runs after this one has committed.
            OrderService.refund_unresolved_item(
                cancelled_item_id, reason="Declined by seller"
            )
            # The declined item leaves the active set; the order may now roll
            # forward over its remaining items (e.g. the rest are all shipped).
            OrderService._recompute_order_status(cancelled_order_id)
            return SellerOrderService._reload_item(cancelled_item_id)

        # #5/#4: a seller advancing this item (-> PROCESSING/SHIPPED) rolls the
        # order-level status up from its items and, on SHIPPED, notifies the
        # buyer. Skipped when the item just reached DELIVERED and the whole
        # order was completed above, which already set the order status.
        if not (status == OrderItem.Status.DELIVERED and all_delivered):
            OrderService._recompute_order_status(order_id)

        return item

    @staticmethod
    def _reload_item(order_item_id):
        """Re-read after refund_unresolved_item, which committed in its own
        scope -- the instance we held is stale."""
        with read_scope() as session:
            return (
                session.query(OrderItem)
                .options(db.joinedload(OrderItem.product))
                .filter_by(id=order_item_id)
                .first()
            )

    @staticmethod
    def get_pending_action_count(seller_id) -> int:
        """How many paid order items are waiting on this seller.

        Deliberately its own endpoint rather than reusing get_seller_order_stats:
        this backs a tab badge, so it gets polled far more often than a
        dashboard, and it should cost one indexed COUNT rather than three
        queries and a SUM over every item the seller has ever sold.

        Same paid-order filter as the queue itself -- a badge that counts orders
        the seller can't act on is worse than no badge.
        """
        with read_scope() as session:
            return (
                session.query(db.func.count(OrderItem.id))
                .join(Order, Order.id == OrderItem.order_id)
                .filter(
                    OrderItem.seller_id == seller_id,
                    OrderItem.status == OrderItem.Status.PENDING,
                    Order.status.notin_(SellerOrderService.UNPAID_ORDER_STATUSES),
                )
                .scalar()
                or 0
            )

    # Trailing window for the trend figures on the seller dashboard (#7): the
    # lifetime totals alone can't show whether a shop is picking up or going
    # quiet.
    STATS_WINDOW_DAYS = 30

    @staticmethod
    def get_seller_order_stats(seller_id):
        with session_scope() as session:
            window_start = datetime.utcnow() - timedelta(
                days=SellerOrderService.STATS_WINDOW_DAYS
            )

            # The unpaid filter matches the queue and the badge. Without it the
            # dashboard counted orders the seller cannot act on, and disagreed
            # with the list right below it.
            paid_only = (
                session.query(OrderItem)
                .join(Order, Order.id == OrderItem.order_id)
                .filter(Order.status.notin_(SellerOrderService.UNPAID_ORDER_STATUSES))
            )
            return {
                "total_orders": paid_only.filter(
                    OrderItem.seller_id == seller_id
                ).count(),
                "pending_orders": paid_only.filter(
                    OrderItem.seller_id == seller_id,
                    OrderItem.status == OrderItem.Status.PENDING,
                ).count(),
                # Paid order items in the trailing window -- the trend count the
                # dashboard needs alongside the lifetime total_orders. Uses the
                # same paid semantics as total_orders so the two are comparable.
                "orders_last_30d": paid_only.filter(
                    OrderItem.seller_id == seller_id,
                    OrderItem.created_at >= window_start,
                ).count(),
                "monthly_earnings": session.query(
                    db.func.sum(OrderItem.price * OrderItem.quantity)
                )
                .filter(
                    OrderItem.seller_id == seller_id,
                    OrderItem.created_at >= window_start,
                )
                .scalar()
                or 0,
                # The window the *_last_30d / monthly_earnings figures cover, so
                # the client can label the trend ("last 30 days") without
                # hard-coding it.
                "stats_window_days": SellerOrderService.STATS_WINDOW_DAYS,
            }
