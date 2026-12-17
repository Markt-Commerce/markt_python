"""Dynamic-split arithmetic for the payment-at-handover model.

At handover a single Paystack charge is split three ways:

  * the **seller** receives the goods subtotal minus Markt's commission;
  * the **rider** receives their delivery earning (``earning_for_drop``);
  * **Markt** keeps the remainder (commission + service fee + delivery margin)
    on the main account.

Paystack takes the seller's and rider's cuts as explicit *flat* shares (in
kobo) in the transaction's inline ``split`` object; whatever is left of the
charged amount stays on the main account, so Markt's share is never sent as a
subaccount and is simply ``total - seller - rider``.

The money math lives here, separate from the HTTP/ORM code in
``PaymentService``, so it can be unit-tested on plain numbers. Everything is
Decimal naira until the final assembly into kobo, matching the NUMERIC(12,2)
money columns and ``app.orders.fees``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, Optional

from app.deliveries.rider_pay import earning_for_drop
from app.libs.money import to_money, to_subunit

ZERO = Decimal("0.00")


@dataclass(frozen=True)
class HandoverShares:
    """The three cuts of a handover charge, in Decimal naira.

    ``seller + rider + markt == total`` always holds: the shares are clamped so
    their sum never exceeds the amount actually charged (Paystack rejects a
    split whose shares exceed the transaction), and Markt absorbs any rounding
    remainder as the main account.
    """

    total: Decimal
    seller: Decimal
    rider: Decimal
    markt: Decimal


def compute_handover_shares(
    *,
    subtotal,
    shipping_fee,
    service_fee,
    total,
    commission_rate: Decimal,
) -> HandoverShares:
    """Split a handover ``total`` into seller / rider / Markt cuts.

    ``subtotal`` is the goods value, ``shipping_fee`` what the buyer pays for
    this drop, ``service_fee`` Markt's buyer-facing fee, and ``total`` the
    amount actually charged (what Paystack will take). ``commission_rate`` is
    the platform's cut of goods (``PLATFORM_COMMISSION_RATE``).

    Seller first (goods), then rider (delivery earning), each clamped so the
    two never exceed ``total``; Markt keeps whatever is left, never negative.
    """
    subtotal = to_money(subtotal) or ZERO
    shipping_fee = to_money(shipping_fee) or ZERO
    total = to_money(total) or ZERO
    commission_rate = Decimal(str(commission_rate))
    if not 0 <= commission_rate <= 1:
        raise ValueError(f"Invalid commission rate: {commission_rate}")

    # Seller: goods minus commission. Clamped into [0, total] defensively.
    commission = to_money(subtotal * commission_rate) or ZERO
    seller = to_money(subtotal - commission) or ZERO
    if seller < ZERO:
        seller = ZERO
    if seller > total:
        seller = total

    # Rider: their delivery earning, but never more than what is left after
    # the seller's cut -- the three shares cannot sum past what was charged.
    rider_earning = earning_for_drop(shipping_fee, stops=1) or ZERO
    remaining_after_seller = to_money(total - seller) or ZERO
    rider = (
        rider_earning
        if rider_earning <= remaining_after_seller
        else remaining_after_seller
    )
    if rider < ZERO:
        rider = ZERO

    markt = to_money(total - seller - rider) or ZERO
    if markt < ZERO:
        markt = ZERO

    return HandoverShares(total=total, seller=seller, rider=rider, markt=markt)


def build_paystack_split(
    *,
    seller_subaccount: str,
    seller_share: Decimal,
    rider_subaccount: Optional[str],
    rider_share: Decimal,
    bearer_type: str = "account",
) -> Dict[str, Any]:
    """Assemble the inline ``split`` object for /transaction/initialize.

    Flat shares in kobo; the main account (Markt) keeps the remainder and bears
    the Paystack fee (``bearer_type="account"``). A subaccount is only included
    when its share is positive, so a zero-earning rider is simply omitted rather
    than sent a kobo-zero line Paystack would reject.
    """
    subaccounts = []
    seller_kobo = to_subunit(seller_share)
    if seller_kobo > 0:
        subaccounts.append({"subaccount": seller_subaccount, "share": seller_kobo})

    rider_kobo = to_subunit(rider_share)
    if rider_subaccount and rider_kobo > 0:
        subaccounts.append({"subaccount": rider_subaccount, "share": rider_kobo})

    return {
        "type": "flat",
        "bearer_type": bearer_type,
        "subaccounts": subaccounts,
    }
