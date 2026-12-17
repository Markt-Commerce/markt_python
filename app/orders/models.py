from enum import Enum
from datetime import datetime
from external.database import db
from app.libs.money import MONEY
from app.libs.models import BaseModel, StatusMixin
from app.libs.helpers import UniqueIdMixin
from sqlalchemy.dialects.postgresql import JSONB


class OrderStatus(Enum):
    PENDING_PAYMENT = "pending_payment"  # Order created, waiting for payment
    READY_FOR_DELIVERY = "ready_for_delivery"
    PENDING = "pending"  # Deprecated: Use PENDING_PAYMENT instead
    PROCESSING = "processing"  # Payment confirmed, order being processed
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"
    RETURNED = "returned"
    FAILED = "failed"  # Payment failed or order failed


class Order(BaseModel, UniqueIdMixin):
    __tablename__ = "orders"
    id_prefix = "ORD_"

    id = db.Column(db.String(12), primary_key=True, default=None)
    buyer_id = db.Column(db.Integer, db.ForeignKey("buyers.id"))
    order_number = db.Column(db.String(21), unique=True)
    subtotal = db.Column(MONEY)
    shipping_fee = db.Column(MONEY)
    tax = db.Column(MONEY)
    discount = db.Column(MONEY)
    # Which chat offer produced that discount, so the offer can be spent when
    # the order is paid rather than when it is created. Without the link there
    # is no way, at payment time, to know what to spend.
    #
    # use_alter, with a name, because this constraint closes a loop:
    # orders -> chat_discounts -> chat_messages -> chat_rooms ->
    # buyer_requests -> order_items -> orders. Every one of those was already
    # there; this column is what joined the ends. SQLAlchemy sorts tables
    # topologically for create_all/drop_all and a cycle has no valid order, so
    # the test suite's schema teardown died with CircularDependencyError.
    #
    # use_alter takes this one constraint out of the sort: the tables are
    # created, then it is added by ALTER, and dropped the same way. The name
    # is required for that and matches the migration's.
    chat_discount_id = db.Column(
        db.Integer,
        db.ForeignKey(
            "chat_discounts.id",
            name="fk_orders_chat_discount_id",
            use_alter=True,
        ),
        nullable=True,
    )
    # Buyer-facing Service Fee (11.3, Phase 0: 2.5%, floor ₦25, ceiling
    # ₦1,000). Nullable: orders from the pre-existing order-first checkout
    # flow predate this fee and never set it.
    service_fee = db.Column(MONEY, nullable=True)
    # Reliability Fee (11.2, Phase 0: 10% of order value, capped ₦1,500) --
    # opt-in, and only ever actually charged if a reroute fires. Rerouting
    # doesn't exist yet (Phase 6), so today this is toggle + estimate only;
    # reliability_fee_estimate is NEVER added to `total`/captured amount.
    reliability_fee_opted_in = db.Column(db.Boolean, default=False, nullable=False)
    reliability_fee_estimate = db.Column(MONEY, nullable=True)
    total = db.Column(MONEY)
    status = db.Column(db.Enum(OrderStatus), default=OrderStatus.PENDING_PAYMENT)
    # Markt Business: the buyer was a business account when this order was
    # placed (app.business.orders.stamp_business_order). Stamped, not derived,
    # so a lapsed subscription later doesn't rewrite order history.
    is_business = db.Column(
        db.Boolean, default=False, nullable=False, server_default="false"
    )
    billing_address = db.Column(JSONB)
    customer_note = db.Column(db.Text)
    idempotency_key = db.Column(
        db.String(100), unique=True, nullable=True
    )  # Prevent duplicate orders
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancel_reason = db.Column(db.Text, nullable=True)
    paystack_split_used = db.Column(db.Boolean, default=False, nullable=False)
    # Relationships
    buyer = db.relationship("Buyer", back_populates="orders")
    items = db.relationship(
        "OrderItem", back_populates="order", cascade="all, delete-orphan"
    )
    payments = db.relationship("Payment", back_populates="order")
    shipping_address = db.relationship(
        "ShippingAddress",
        uselist=False,
        back_populates="order",
        cascade="all, delete-orphan",
    )
    shipments = db.relationship("Shipment", back_populates="order")
    returns = db.relationship("OrderReturn", back_populates="order", lazy="dynamic")

    def generate_order_number(self):
        # Implement your order number generation logic
        return f"ORD-{datetime.now().strftime('%Y%m%d')}-{self.id.split('_')[1]}"

    @property
    def is_paid(self) -> bool:
        """Whether a completed payment exists for this order.

        Mode-agnostic: true for an escrow order charged at checkout and for a
        handover order paid at the door. The payment-at-handover web/mobile UI
        reads this to tell an unpaid placed order (show "Pay now") from one
        already paid (show the delivery code), since both sit at
        READY_FOR_DELIVERY until proof-of-delivery.
        """
        from app.payments.models import PaymentStatus

        return any(p.status == PaymentStatus.COMPLETED for p in (self.payments or []))

    @property
    def shipping_address_dict(self):
        """Expose shipping address as a plain dict for schemas that expect a mapping."""
        addr = self.shipping_address
        if not addr:
            return None
        return {
            "recipient_name": addr.recipient_name,
            "street_address": addr.street_address,
            "city": addr.city,
            "state": addr.state,
            "postal_code": addr.postal_code,
            "country": addr.country,
            "latitude": addr.latitude,
            "longitude": addr.longitude,
        }


class FulfilmentPreference(Enum):
    """6: the buyer's substitution preference, set at checkout. Stored per
    OrderItem (matching the 5.1 data model) rather than only on Order --
    the rerouting engine (app.fulfilment.rerouting) reads it per item, and
    this avoids a join back to Order every time it does. In practice the
    buyer picks one preference for the whole order at checkout and it's
    stamped onto every item Order.create_order_from_checkout_snapshot
    creates (see PaymentService.initialize_checkout_payment)."""

    # Markt may automatically reroute within the market. Default.
    AUTO = "auto"
    # Markt may find a candidate but must get buyer approval (6.1) before
    # committing a material substitution -- a non-material one (same
    # product/variant, same price, different seller) still proceeds
    # silently, same as AUTO.
    ASK = "ask"
    # Only the originally chosen seller may fulfil; no rerouting at all --
    # a decline/timeout skips straight to escalation (7.1 step 2).
    SELLER_ONLY = "seller_only"


class OrderItem(BaseModel, StatusMixin):
    __tablename__ = "order_items"

    class Status(Enum):
        PENDING = "pending"
        PROCESSING = "processing"
        SHIPPED = "shipped"
        DELIVERED = "delivered"
        CANCELLED = "cancelled"

    # Single source of truth for legal status transitions, used by every code
    # path that moves an item forward (seller self-reported shipping,
    # Markt-rider pickup/POD) so none of them can drift out of sync with the
    # others. PROCESSING->DELIVERED is allowed directly because a
    # rider-confirmed POD is authoritative even if the pickup step was never
    # separately recorded -- the buyer having the item in hand shouldn't be
    # blocked on earlier bookkeeping.
    VALID_STATUS_TRANSITIONS = {
        Status.PENDING: [Status.PROCESSING, Status.CANCELLED],
        Status.PROCESSING: [Status.SHIPPED, Status.DELIVERED, Status.CANCELLED],
        Status.SHIPPED: [Status.DELIVERED],
    }

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.String(12), db.ForeignKey("orders.id"))
    product_id = db.Column(db.String(12), db.ForeignKey("products.id"))
    variant_id = db.Column(
        db.Integer, db.ForeignKey("product_variants.id"), nullable=True
    )
    seller_id = db.Column(db.Integer, db.ForeignKey("sellers.id"))
    quantity = db.Column(db.Integer)
    price = db.Column(MONEY)
    # What was actually bought, frozen at the moment of buying.
    #
    # `price` has always been a snapshot; the name and the photo were not --
    # they were read live off the product through the relationship. So a
    # seller who edited a listing after a sale changed what the buyer saw in
    # their own order history, and the app now lets sellers change photos,
    # which is precisely the bait-and-switch that makes this worth storing.
    #
    # Nullable, and read with the live product as a fallback: orders placed
    # before this shipped have no snapshot and must still render.
    product_name = db.Column(db.String(255), nullable=True)
    product_image_url = db.Column(db.String(500), nullable=True)
    # When this item was marked DELIVERED -- starts the settlement hold
    # (Phase 0: 12h). Set by whichever path transitions the item, never by
    # WalletService itself.
    delivered_at = db.Column(db.DateTime, nullable=True)
    # Set once WalletService.settle_order_item has actually run for this
    # item (regardless of whether it paid out or determined nothing was
    # owed) -- lets the settlement worker query "still pending" cheaply
    # without re-deriving that from the wallet ledger.
    settled_at = db.Column(db.DateTime, nullable=True)
    # 6: buyer substitution preference for this item. Nullable-in-effect
    # via the default -- old-flow orders (cart checkout, pre-Phase 6) never
    # set this explicitly and get AUTO, which matches their actual
    # behaviour today (no rerouting existed before this, so nothing changes
    # for them).
    fulfilment_preference = db.Column(
        db.Enum(FulfilmentPreference),
        default=FulfilmentPreference.AUTO,
        nullable=False,
    )
    # 5.1: sum of this item's currently-ACTIVE FulfilmentAllocation
    # quantities -- "actual seller commitments," distinct from `quantity`
    # (the *requested* amount). Recomputed (not incrementally tracked) by
    # FulfilmentService.create_allocation and ReroutingService.attempt_reroute
    # whenever this item's allocations change, since a live recompute at
    # those specific touch points is more robust than a change-by-change
    # counter threaded through every allocation-lifecycle call site.
    fulfilled_quantity = db.Column(db.Integer, default=0, nullable=False)
    # 5.1: "all-or-nothing" flag. True (default): if a shortfall can't be
    # fully covered by the fulfilment deadline, accept whatever quantity
    # WAS secured -- `quantity` itself is reduced to match, and the buyer
    # is refunded for the difference (see
    # ReroutingService.attempt_reroute's give-up branch and
    # OrderService.refund_partial_quantity). False: never ship less than
    # requested -- release everything secured so far and escalate the
    # whole item instead (5.2's own explicit "all-or-nothing" example: 10
    # units needed for an event, a partial delivery is useless).
    allow_partial_quantity = db.Column(db.Boolean, default=True, nullable=False)

    # Relationships
    order = db.relationship("Order", back_populates="items")
    product = db.relationship("Product")
    variant = db.relationship("ProductVariant")
    seller = db.relationship("Seller")

    def transition_to(self, new_status: "OrderItem.Status") -> None:
        """Apply a status change, raising ValueError if it isn't a legal transition."""
        allowed = OrderItem.VALID_STATUS_TRANSITIONS.get(self.status, [])
        if new_status not in allowed:
            raise ValueError(f"Cannot transition from {self.status} to {new_status}")
        self.status = new_status


class ShippingAddress(BaseModel):
    __tablename__ = "shipping_addresses"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.String(12), db.ForeignKey("orders.id"))
    recipient_name = db.Column(db.String(100))
    street_address = db.Column(db.String(255))
    city = db.Column(db.String(100))
    state = db.Column(db.String(100))
    postal_code = db.Column(db.String(20))
    country = db.Column(db.String(100))
    # These two are essential for delivery charge calculation and logistics
    # if the longtitude and latitude are not provided, we can use a geocoding service to get them from the address
    longitude = db.Column(db.Float)
    latitude = db.Column(db.Float)
    # 10.1: which Area (app.markets.models.Area) this address resolves to
    # for delivery-run purposes -- a DeliveryRun serves one Market -> one
    # Area. Nullable: resolved best-effort from lat/lon at order-creation
    # time (see app.markets.services.MarketService.resolve_area_for_coordinates)
    # rather than required at checkout, since Areas are a small, curated
    # set (initially 3 campuses) and most addresses won't match one yet.
    # An order whose address doesn't resolve to any Area simply isn't
    # eligible to join a run until it does -- flagged, not faked.
    area_id = db.Column(db.Integer, db.ForeignKey("areas.id"), nullable=True)

    order = db.relationship("Order", back_populates="shipping_address")
    area = db.relationship("Area")


class Shipment(BaseModel):
    __tablename__ = "shipments"

    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.String(12), db.ForeignKey("orders.id"))
    carrier = db.Column(db.String(50))
    tracking_number = db.Column(db.String(100))
    tracking_url = db.Column(db.String(255))
    status = db.Column(db.String(50))
    shipped_at = db.Column(db.DateTime)
    delivered_at = db.Column(db.DateTime)

    order = db.relationship("Order", back_populates="shipments")


class OrderReturnStatus(Enum):
    REQUESTED = "requested"
    APPROVED = "approved"
    REJECTED = "rejected"
    REFUNDED = "refunded"


class OrderReturn(BaseModel, UniqueIdMixin):
    __tablename__ = "order_returns"
    id_prefix = "RET_"

    id = db.Column(db.String(12), primary_key=True, default=None)
    order_id = db.Column(db.String(12), db.ForeignKey("orders.id"), nullable=False)
    buyer_id = db.Column(db.Integer, db.ForeignKey("buyers.id"), nullable=False)
    reason = db.Column(db.Text, nullable=False)
    status = db.Column(
        db.Enum(OrderReturnStatus), default=OrderReturnStatus.REQUESTED, nullable=False
    )
    refund_amount = db.Column(MONEY, nullable=True)
    seller_notes = db.Column(db.Text, nullable=True)

    order = db.relationship("Order", back_populates="returns")
    buyer = db.relationship("Buyer")
