"""Payment-at-handover + dynamic-split tests.

Covers the money math (split shares), the Paystack split assembly, the mode
switch, rider payout onboarding, the webhook routing, the handover completion,
and the escrow-endpoint guards. Unit style, mirroring test_phase3_marketplace
and test_wallet: SimpleNamespace fakes and monkeypatched session_scope.
"""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app.libs.errors import ConflictError, ValidationError
from app.payments import mode as payment_mode
from app.payments.services import PaymentService
from app.payments.models import PaymentStatus
from app.payments.split import (
    HandoverShares,
    build_paystack_split,
    compute_handover_shares,
)
from app.orders.models import OrderStatus
from app.wallet.services import WalletService


# --------------------------------------------------------------------------- #
# Split math
# --------------------------------------------------------------------------- #


def test_shares_sum_to_total_and_split_three_ways():
    shares = compute_handover_shares(
        subtotal=1000,
        shipping_fee=500,
        service_fee=25,
        total=1525,
        commission_rate=Decimal("0.10"),
    )
    # seller = goods - 10% commission
    assert shares.seller == Decimal("900.00")
    # rider = 80% of the delivery fee (above the 200 floor)
    assert shares.rider == Decimal("400.00")
    # Markt keeps commission + service fee + delivery margin
    assert shares.markt == Decimal("225.00")
    # and the three always reconstruct the charged total
    assert (
        shares.seller + shares.rider + shares.markt
        == shares.total
        == Decimal("1525.00")
    )


def test_rider_floor_applies_on_a_small_delivery_fee():
    # 80% of 100 is 80, below the 200 floor -> rider earns the floor.
    shares = compute_handover_shares(
        subtotal=1000,
        shipping_fee=100,
        service_fee=25,
        total=1125,
        commission_rate=Decimal("0.10"),
    )
    assert shares.rider == Decimal("200.00")
    assert shares.seller + shares.rider + shares.markt == shares.total


def test_zero_delivery_fee_gives_no_rider_share():
    shares = compute_handover_shares(
        subtotal=1000,
        shipping_fee=0,
        service_fee=25,
        total=1025,
        commission_rate=Decimal("0.10"),
    )
    assert shares.rider == Decimal("0.00")
    assert shares.markt == Decimal("125.00")  # 100 commission + 25 service


def test_shares_never_exceed_total_even_when_fees_are_large():
    # Degenerate: service fee alone priced so the clamp has to bite.
    shares = compute_handover_shares(
        subtotal=100,
        shipping_fee=1000,
        service_fee=0,
        total=100,  # charged less than the parts imply
        commission_rate=Decimal("0.10"),
    )
    assert (
        shares.seller + shares.rider + shares.markt == shares.total == Decimal("100.00")
    )
    assert shares.markt >= Decimal("0.00")


def test_invalid_commission_rate_rejected():
    with pytest.raises(ValueError):
        compute_handover_shares(
            subtotal=100,
            shipping_fee=0,
            service_fee=0,
            total=100,
            commission_rate=Decimal("1.5"),
        )


# --------------------------------------------------------------------------- #
# Paystack split assembly
# --------------------------------------------------------------------------- #


def test_build_split_is_flat_kobo_with_main_account_bearer():
    split = build_paystack_split(
        seller_subaccount="ACCT_seller",
        seller_share=Decimal("900.00"),
        rider_subaccount="ACCT_rider",
        rider_share=Decimal("400.00"),
    )
    assert split["type"] == "flat"
    assert split["bearer_type"] == "account"
    assert split["subaccounts"] == [
        {"subaccount": "ACCT_seller", "share": 90000},
        {"subaccount": "ACCT_rider", "share": 40000},
    ]


def test_build_split_omits_rider_with_no_share_or_no_subaccount():
    # No subaccount -> rider line dropped.
    split = build_paystack_split(
        seller_subaccount="ACCT_seller",
        seller_share=Decimal("900.00"),
        rider_subaccount=None,
        rider_share=Decimal("400.00"),
    )
    assert split["subaccounts"] == [{"subaccount": "ACCT_seller", "share": 90000}]

    # Zero share -> rider line dropped even with a subaccount.
    split = build_paystack_split(
        seller_subaccount="ACCT_seller",
        seller_share=Decimal("900.00"),
        rider_subaccount="ACCT_rider",
        rider_share=Decimal("0.00"),
    )
    assert split["subaccounts"] == [{"subaccount": "ACCT_seller", "share": 90000}]


# --------------------------------------------------------------------------- #
# Mode switch
# --------------------------------------------------------------------------- #


def test_mode_defaults_to_escrow(monkeypatch):
    monkeypatch.setattr(payment_mode, "config", lambda *a, **k: "escrow")
    assert payment_mode.handover_mode() is False


def test_handover_mode_detected(monkeypatch):
    monkeypatch.setattr(payment_mode, "config", lambda *a, **k: "HANDOVER")
    assert payment_mode.handover_mode() is True


# --------------------------------------------------------------------------- #
# Escrow entry points closed in handover mode
# --------------------------------------------------------------------------- #


def test_create_payment_closed_in_handover_mode(monkeypatch):
    monkeypatch.setattr("app.payments.services.handover_mode", lambda: True)
    with pytest.raises(ValidationError):
        PaymentService.create_payment("ORD_1", 1000.0)


def test_initialize_checkout_payment_closed_in_handover_mode(monkeypatch):
    monkeypatch.setattr("app.payments.services.handover_mode", lambda: True)
    with pytest.raises(ValidationError):
        PaymentService.initialize_checkout_payment(1, {})


def test_topup_closed_in_handover_mode(monkeypatch):
    monkeypatch.setattr("app.payments.mode.handover_mode", lambda: True)
    with pytest.raises(ValidationError):
        WalletService.initialize_topup("USR_1", 1000.0)


# --------------------------------------------------------------------------- #
# Webhook routing
# --------------------------------------------------------------------------- #


@patch("app.payments.services.PaymentService.complete_handover_payment")
@patch("app.payments.services.PaymentService.complete_payment")
def test_webhook_routes_hpay_reference_to_handover(mock_escrow, mock_handover):
    mock_handover.return_value = True
    data = {"reference": "HPAY_PAY_1", "metadata": {}}
    assert PaymentService._handle_successful_charge(data) is True
    mock_handover.assert_called_once()
    mock_escrow.assert_not_called()


@patch("app.payments.services.PaymentService.complete_handover_payment")
@patch("app.payments.services.PaymentService.complete_payment")
def test_webhook_routes_handover_metadata_to_handover(mock_escrow, mock_handover):
    mock_handover.return_value = True
    data = {"reference": "SOMEREF", "metadata": {"type": "handover"}}
    assert PaymentService._handle_successful_charge(data) is True
    mock_handover.assert_called_once()
    mock_escrow.assert_not_called()


# --------------------------------------------------------------------------- #
# Handover completion
# --------------------------------------------------------------------------- #


@patch("app.payments.services.PaymentService._invalidate_payment_cache")
@patch("app.payments.services.PaymentService._emit_payment_confirmed")
@patch("app.payments.services.PaymentService._send_payment_notifications")
def test_complete_handover_marks_split_used_and_does_not_notify_seller(
    mock_notify, _mock_emit, _mock_cache
):
    order = SimpleNamespace(
        paystack_split_used=False,
        status=OrderStatus.READY_FOR_DELIVERY,
        order_number="ORD-1",
        generate_order_number=lambda: "ORD-1",
    )
    payment = MagicMock()
    payment.id = "PAY_1"
    payment.status = PaymentStatus.PENDING
    payment.order = order
    payment.order_id = "ORD_1"

    def _transition(new):
        payment.status = new

    payment.transition_to.side_effect = _transition

    session = MagicMock()
    session.query.return_value.with_for_update.return_value.filter_by.return_value.first.return_value = (
        payment
    )

    with patch("app.payments.services.session_scope") as mock_scope:
        mock_scope.return_value.__enter__.return_value = session
        assert PaymentService.complete_handover_payment(payment_id="PAY_1") is True

    assert payment.status == PaymentStatus.COMPLETED
    assert order.paystack_split_used is True
    # The seller was told at placement; the handover receipt is buyer-only.
    mock_notify.assert_called_once()
    assert mock_notify.call_args.kwargs.get("notify_seller") is False


@patch("app.payments.services.PaymentService._invalidate_payment_cache")
@patch("app.payments.services.PaymentService._send_payment_notifications")
def test_complete_handover_is_idempotent(mock_notify, _mock_cache):
    order = SimpleNamespace(
        paystack_split_used=True,
        status=OrderStatus.DELIVERED,
        order_number="ORD-1",
    )
    payment = MagicMock()
    payment.id = "PAY_1"
    payment.status = PaymentStatus.COMPLETED  # already done
    payment.order = order
    payment.order_id = "ORD_1"

    session = MagicMock()
    session.query.return_value.with_for_update.return_value.filter_by.return_value.first.return_value = (
        payment
    )

    with patch("app.payments.services.session_scope") as mock_scope:
        mock_scope.return_value.__enter__.return_value = session
        assert PaymentService.complete_handover_payment(payment_id="PAY_1") is True

    payment.transition_to.assert_not_called()
    mock_notify.assert_not_called()


# --------------------------------------------------------------------------- #
# Build split orchestration
# --------------------------------------------------------------------------- #


def test_build_handover_split_requires_seller_subaccount(monkeypatch):
    monkeypatch.setattr(
        PaymentService, "_resolve_subaccount_split", staticmethod(lambda order: None)
    )
    order = SimpleNamespace(
        id="ORD_1",
        items=[],
        subtotal=1000,
        shipping_fee=500,
        service_fee=25,
        total=1525,
    )
    with pytest.raises(ValidationError):
        PaymentService._build_handover_split(MagicMock(), order)


def test_build_handover_split_requires_rider_subaccount_when_rider_earns(monkeypatch):
    monkeypatch.setattr(
        PaymentService,
        "_resolve_subaccount_split",
        staticmethod(lambda order: {"subaccount_code": "ACCT_seller"}),
    )
    monkeypatch.setattr(
        PaymentService,
        "_resolve_handover_rider_subaccount",
        staticmethod(lambda session, order_id: None),
    )
    order = SimpleNamespace(
        id="ORD_1",
        items=[],
        subtotal=1000,
        shipping_fee=500,
        service_fee=25,
        total=1525,
    )
    with pytest.raises(ValidationError):
        PaymentService._build_handover_split(MagicMock(), order)


def test_build_handover_split_assembles_both_subaccounts(monkeypatch):
    monkeypatch.setattr(
        PaymentService,
        "_resolve_subaccount_split",
        staticmethod(lambda order: {"subaccount_code": "ACCT_seller"}),
    )
    monkeypatch.setattr(
        PaymentService,
        "_resolve_handover_rider_subaccount",
        staticmethod(lambda session, order_id: "ACCT_rider"),
    )
    order = SimpleNamespace(
        id="ORD_1",
        items=[],
        subtotal=1000,
        shipping_fee=500,
        service_fee=25,
        total=1525,
    )
    split, shares = PaymentService._build_handover_split(MagicMock(), order)
    codes = {s["subaccount"] for s in split["subaccounts"]}
    assert codes == {"ACCT_seller", "ACCT_rider"}
    assert isinstance(shares, HandoverShares)
    assert shares.seller + shares.rider + shares.markt == shares.total


# --------------------------------------------------------------------------- #
# Rider payout onboarding
# --------------------------------------------------------------------------- #


@patch("app.wallet.paystack_subaccounts.PaystackSubaccountClient.create_subaccount")
def test_register_rider_payout_account(mock_create):
    mock_create.return_value = {"subaccount_code": "ACCT_rider1"}
    rider = SimpleNamespace(
        id="DEL_1",
        name="Musa the Rider",
        paystack_subaccount_code=None,
        payout_bank_code=None,
        payout_account_number=None,
        payout_account_name=None,
    )
    session = MagicMock()
    session.query.return_value.get.return_value = rider

    with patch("app.wallet.services.session_scope") as mock_scope:
        mock_scope.return_value.__enter__.return_value = session
        result = WalletService.register_rider_payout_account(
            "DEL_1",
            bank_code="058",
            account_number="0123456789",
            account_name="Musa Bello",
        )

    assert result["subaccount_code"] == "ACCT_rider1"
    # Standing percentage is zero -- the share is set per transaction.
    assert mock_create.call_args.kwargs["percentage_charge"] == 0


# --------------------------------------------------------------------------- #
# Unpaid-order fulfilment (placement)
# --------------------------------------------------------------------------- #


def _order_for_fulfilment(status):
    item = SimpleNamespace(
        id=1,
        seller_id=7,
        quantity=2,
        product_id="PRD_1",
        status=SimpleNamespace(),
    )
    # OrderItem.Status.PENDING comparison inside begin_unpaid_fulfilment: give
    # the item a status that is not PENDING so the transition branch is a
    # no-op we don't have to model.
    return SimpleNamespace(
        id="ORD_1",
        status=status,
        order_number="ORD-1",
        items=[item],
        generate_order_number=lambda: "ORD-1",
    )


def test_begin_unpaid_fulfilment_is_idempotent_past_placement():
    from app.orders.services import OrderService

    order = _order_for_fulfilment(OrderStatus.READY_FOR_DELIVERY)
    session = MagicMock()
    session.query.return_value.with_for_update.return_value.get.return_value = order

    with patch("app.orders.services.session_scope") as mock_scope:
        mock_scope.return_value.__enter__.return_value = session
        # Already past PENDING_PAYMENT -> no-op, returns False.
        assert OrderService.begin_unpaid_fulfilment("ORD_1") is False


@patch("app.payments.services.PaymentService._open_seller_windows")
@patch("app.payments.services.PaymentService._dispatch_delivery")
@patch("app.payments.services.PaymentService._spend_chat_discount")
@patch("app.payments.services.PaymentService._clear_purchased_items_from_cart")
@patch("app.products.services.ProductService.reduce_inventory_for_order")
@patch("app.delivery_pricing.dispatch.mark_paid")
def test_begin_unpaid_fulfilment_runs_side_effects_for_fresh_order(
    mock_mark_paid, mock_reduce, _mock_cart, _mock_discount, mock_dispatch, mock_windows
):
    from app.orders.services import OrderService

    mock_mark_paid.return_value = SimpleNamespace()  # a delivery exists -> dispatch
    order = _order_for_fulfilment(OrderStatus.PENDING_PAYMENT)
    session = MagicMock()
    session.query.return_value.with_for_update.return_value.get.return_value = order

    with patch("app.orders.services.session_scope") as mock_scope:
        mock_scope.return_value.__enter__.return_value = session
        assert OrderService.begin_unpaid_fulfilment("ORD_1") is True

    assert order.status == OrderStatus.READY_FOR_DELIVERY
    mock_reduce.assert_called_once()
    mock_dispatch.assert_called_once_with("ORD_1")
    mock_windows.assert_called_once()
    # The seller window spec carries the item's seller.
    specs = mock_windows.call_args[0][0]
    assert specs == [(1, 7, 2, "PRD_1")]


# --------------------------------------------------------------------------- #
# Handover release gate
# --------------------------------------------------------------------------- #


def test_order_has_completed_payment_true_and_false():
    session = MagicMock()
    # A completed payment row exists.
    session.query.return_value.filter_by.return_value.first.return_value = object()
    with patch("app.payments.services.read_scope") as mock_scope:
        mock_scope.return_value.__enter__.return_value = session
        assert PaymentService.order_has_completed_payment("ORD_1") is True

    # None -> not paid.
    session.query.return_value.filter_by.return_value.first.return_value = None
    with patch("app.payments.services.read_scope") as mock_scope:
        mock_scope.return_value.__enter__.return_value = session
        assert PaymentService.order_has_completed_payment("ORD_1") is False


# --------------------------------------------------------------------------- #
# Public payment-config endpoint + order paid flag
# --------------------------------------------------------------------------- #


def test_payment_config_reports_handover(monkeypatch):
    monkeypatch.setattr("app.payments.mode.config", lambda *a, **k: "handover")

    payload = payment_mode.public_payment_config()
    assert payload["payment_mode"] == "handover"
    assert payload["payment_at_handover"] is True
    assert "currency" in payload
    # Secret key must never be exposed; only the public key may be.
    assert "secret_key" not in payload


def test_payment_config_reports_escrow_by_default(monkeypatch):
    monkeypatch.setattr("app.payments.mode.config", lambda *a, **k: "escrow")

    payload = payment_mode.public_payment_config()
    assert payload["payment_mode"] == "escrow"
    assert payload["payment_at_handover"] is False


def test_order_is_paid_reflects_completed_payment():
    from app.orders.models import Order

    unpaid = SimpleNamespace(payments=[SimpleNamespace(status=PaymentStatus.PENDING)])
    paid = SimpleNamespace(
        payments=[
            SimpleNamespace(status=PaymentStatus.PENDING),
            SimpleNamespace(status=PaymentStatus.COMPLETED),
        ]
    )
    no_payments = SimpleNamespace(payments=[])

    # Bind the property's getter directly to the fakes.
    assert Order.is_paid.fget(unpaid) is False
    assert Order.is_paid.fget(paid) is True
    assert Order.is_paid.fget(no_payments) is False


@patch("app.wallet.paystack_subaccounts.PaystackSubaccountClient.create_subaccount")
def test_register_rider_payout_rejects_duplicate(mock_create):
    rider = SimpleNamespace(id="DEL_1", name="R", paystack_subaccount_code="ACCT_x")
    session = MagicMock()
    session.query.return_value.get.return_value = rider
    with patch("app.wallet.services.session_scope") as mock_scope:
        mock_scope.return_value.__enter__.return_value = session
        with pytest.raises(ConflictError):
            WalletService.register_rider_payout_account(
                "DEL_1", bank_code="058", account_number="0123456789", account_name="R"
            )
    mock_create.assert_not_called()
