"""Paystack's test bank (001) is offered with test keys, never with live ones.

Test mode allows three account lookups a day at real banks; 001 has no
such limit but is missing from Paystack's own /bank list.
"""

from unittest.mock import patch

from app.wallet.paystack_banks import PaystackBankClient

BANKS = [{"id": 1, "name": "Zenith Bank", "code": "057", "slug": "z", "type": "nuban"}]


def with_key(key):
    return patch("app.payments.services.PaymentService.PAYSTACK_SECRET_KEY", key)


def test_test_keys_put_the_test_bank_first():
    with with_key("sk_test_abc"):
        out = PaystackBankClient._with_test_bank(list(BANKS))
    assert out[0]["code"] == "001"
    assert out[1:] == BANKS


def test_live_keys_never_show_it():
    with with_key("sk_live_abc"):
        assert PaystackBankClient._with_test_bank(list(BANKS)) == BANKS


def test_not_added_twice():
    with with_key("sk_test_abc"):
        once = PaystackBankClient._with_test_bank(list(BANKS))
        assert PaystackBankClient._with_test_bank(once) == once
