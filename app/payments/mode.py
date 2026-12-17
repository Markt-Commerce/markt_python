"""Which payment architecture is live for this deployment.

Paystack approved Markt's live account only under the **payment-at-handover +
dynamic-split** model (2026-12-11): the buyer pays at handover, a single charge
is split to the seller's and rider's Paystack subaccounts, and Markt never holds
customer funds. The original **escrow** model (charge at checkout, hold in
Markt's balance, settle sellers from the wallet after delivery) is the opposite
of what Paystack permits, so the migration ships behind this switch:

  * "escrow"   -- the original hold-and-release flow (default; unchanged).
  * "handover" -- the approved split-at-handover flow.

Read through here rather than off ``settings`` directly so a single function is
the authority every code path consults, and so tests can flip the mode with a
monkeypatch (mirroring ``app.payments.preauth.preauth_enabled``).
"""

from __future__ import annotations

from decouple import config

ESCROW = "escrow"
HANDOVER = "handover"


def payment_mode() -> str:
    """The active payment architecture, lowercased. Defaults to "escrow"."""
    return config("PAYMENT_MODE", default=ESCROW).strip().lower()


def handover_mode() -> bool:
    """True when this deployment runs the payment-at-handover + split model."""
    return payment_mode() == HANDOVER


def public_payment_config() -> dict:
    """The payment config a frontend may read to pick its flow. No secrets:
    the Paystack *public* key only, so one app build can adapt to whichever
    server it points at (test = handover, live = escrow until the flip)."""
    from main.config import settings

    return {
        "payment_mode": payment_mode(),
        "payment_at_handover": handover_mode(),
        "currency": settings.PAYMENT_CURRENCY,
        "paystack_public_key": settings.PAYSTACK_PUBLIC_KEY,
    }
