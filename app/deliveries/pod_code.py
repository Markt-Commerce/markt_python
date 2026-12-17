"""The delivery code a buyer gives their rider at the door.

It used to be a UUID. The buyer app tells buyers to read it out to the
rider, and nobody reads thirty-six characters of hex aloud on a doorstep,
so riders were left with the camera or nothing. It is six digits now:
short enough to say, and the QR code encodes the same digits, so scanning
still works.

Six digits is guessable where a UUID was not, so wrong attempts are
counted per order and capped. Only the assigned rider can submit a code at
all (the callers check that first), which leaves this cap as the only
thing between a rider and a brute force of their own delivery.

Codes issued before this change are UUIDs and still match: comparison
ignores spaces and hyphens, so "482 913", "482-913" and a pasted UUID all
compare the way a person would expect.
"""

import logging
import secrets

from app.libs.errors import ValidationError
from external.redis import redis_client

logger = logging.getLogger(__name__)

CODE_DIGITS = 6
MAX_WRONG_ATTEMPTS = 5
LOCKOUT_SECONDS = 15 * 60


def new_delivery_code() -> str:
    """Six random digits, leading zeros kept."""
    return f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}d}"


def _normalise(code: str) -> str:
    return "".join(ch for ch in (code or "") if ch not in " -\t\n").lower()


def _attempts_key(order_id: str) -> str:
    return f"pod_code_attempts:{order_id}"


def _wrong_attempts(order_id: str) -> int:
    try:
        value = redis_client.get(_attempts_key(order_id))
        return int(value or 0)
    except Exception:  # noqa: BLE001 -- see below
        # Fail open. A Redis outage must not stop every delivery in the
        # country from being confirmed; the cap is a brake, not the lock.
        logger.warning("POD attempt counter unavailable", exc_info=True)
        return 0


def _record_wrong_attempt(order_id: str) -> None:
    try:
        key = _attempts_key(order_id)
        count = redis_client.incr(key)
        if count == 1:
            redis_client.expire(key, LOCKOUT_SECONDS)
    except Exception:  # noqa: BLE001
        logger.warning("Could not record a wrong POD attempt", exc_info=True)


def _clear_attempts(order_id: str) -> None:
    try:
        redis_client.delete(_attempts_key(order_id))
    except Exception:  # noqa: BLE001
        pass


def check_delivery_code(order_id: str, expected: str, given: str) -> None:
    """Raise ValidationError unless `given` is this order's code.

    Locked after MAX_WRONG_ATTEMPTS wrong tries for LOCKOUT_SECONDS. The
    lockout message is deliberately different from "wrong code", so a rider
    who is locked out stops asking the buyer to repeat a code that may well
    be right.
    """
    if _wrong_attempts(order_id) >= MAX_WRONG_ATTEMPTS:
        raise ValidationError(
            "Too many wrong codes for this order. Wait 15 minutes, or "
            "contact support if the buyer's code keeps being refused.",
            status_code=429,
        )

    if not expected or _normalise(expected) != _normalise(given):
        _record_wrong_attempt(order_id)
        raise ValidationError("Invalid QR code")

    _clear_attempts(order_id)
