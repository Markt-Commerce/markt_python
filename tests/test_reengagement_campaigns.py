"""Guards for the server-driven re-engagement layer
(app/notifications/reengagement.py, docs/REENGAGEMENT_NOTIFICATIONS_SPEC.md).

Same bug class the rest of test_notification_service.py protects against: a
re-engagement type that falls back to WEBSOCKET-only delivery would never
reach the closed app it exists to reach. Plus coverage of the shared guard's
pure logic (quiet hours, money formatting), which needs no DB.
"""

from datetime import datetime

from app.notifications.models import NotificationType
from app.notifications.services import NotificationService, DeliveryChannel
from app.notifications import reengagement


REENGAGEMENT_TYPES = (
    # First wave.
    NotificationType.REENGAGEMENT_INACTIVITY,
    NotificationType.ABANDONED_CART,
    NotificationType.STREAK_AT_RISK,
    NotificationType.SAVED_ITEM_SALE,
    NotificationType.FULFILMENT_REMINDER,
    NotificationType.SELLER_WEEKLY_DIGEST,
    # Second wave.
    NotificationType.SAVED_ITEM_STOCK,
    NotificationType.REQUEST_EXPIRING_SOON,
    NotificationType.REQUEST_OFFERS_WAITING,
    NotificationType.FOLLOWED_SELLER_NEW,
    NotificationType.LISTING_OUT_OF_STOCK,
    NotificationType.SELLER_INACTIVITY,
    NotificationType.TIER_ALMOST_THERE,
    NotificationType.LEADERBOARD_WEEKLY_RESET,
)


def test_reengagement_types_push_and_are_not_websocket_only():
    """Each must have a CHANNEL_CONFIG entry with PUSH -- a missing entry
    defaults to WEBSOCKET-only, which for a user who is by definition offline
    means nothing is ever delivered."""
    for ntype in REENGAGEMENT_TYPES:
        config = NotificationService.CHANNEL_CONFIG.get(ntype)
        assert config is not None, f"{ntype} has no CHANNEL_CONFIG entry"
        assert DeliveryChannel.PUSH in config.get("channels", []), ntype
        # These target offline users, so no live WebSocket should be attempted.
        assert config.get("immediate_websocket") is False, ntype
        assert config.get("always_push") is True, ntype


def test_reengagement_types_have_templates():
    for ntype in REENGAGEMENT_TYPES:
        assert ntype in NotificationService.TEMPLATES, ntype


def test_marketing_cap_set_is_a_subset_of_configured_types():
    for ntype in reengagement._MARKETING_TYPES:
        assert ntype in NotificationService.CHANNEL_CONFIG
        assert ntype in NotificationService.TEMPLATES


def test_quiet_hours_window(monkeypatch):
    def at(hour):
        monkeypatch.setattr(
            reengagement, "market_now", lambda: datetime(2026, 1, 1, hour, 0, 0)
        )
        return reengagement._in_quiet_hours()

    # Window is 21:00 -> 08:00 (crosses midnight).
    assert at(22) is True
    assert at(2) is True
    assert at(7) is True
    assert at(8) is False
    assert at(12) is False
    assert at(20) is False


def test_money_formatting():
    assert reengagement._ngn(1500) == "₦1,500"
    assert reengagement._ngn(0) == "₦0"
    assert reengagement._ngn(None) == "₦0"


def test_kill_switch_defaults_off(monkeypatch):
    monkeypatch.delenv("REENGAGEMENT_ENABLED", raising=False)
    assert reengagement._enabled() is False
    monkeypatch.setenv("REENGAGEMENT_ENABLED", "true")
    assert reengagement._enabled() is True
    monkeypatch.setenv("REENGAGEMENT_ENABLED", "0")
    assert reengagement._enabled() is False
