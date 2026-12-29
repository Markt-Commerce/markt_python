from celery.schedules import crontab

CELERYBEAT_SCHEDULE = {
    # Delivery offers. Frequent on purpose: this is what releases a hold
    # whose countdown ran out, and an order held by a phone that went quiet
    # is an order nobody can take until this runs.
    "sweep-delivery-offers": {
        "task": "app.deliveries.tasks.sweep_delivery_offers",
        "schedule": crontab(minute="*"),  # Every minute
        "options": {"queue": "default"},
    },
    # Feed generation tasks
    "generate-personalized-feeds": {
        "task": "app.socials.tasks.generate_all_feeds",
        "schedule": crontab(hour="1", minute="0"),  # Daily at 1 AM
        "options": {"queue": "social"},
    },
    "generate-discovery-feeds": {
        "task": "app.socials.tasks.generate_discovery_feeds",
        "schedule": crontab(hour="3", minute="0"),  # Daily at 3 AM
        "options": {"queue": "social"},
    },
    # Content trending updates
    "update-trending-content": {
        "task": "app.socials.tasks.update_popular_content",
        "schedule": crontab(minute="*/30"),  # Every 30 minutes
        "options": {"queue": "social"},
    },
    "update-category-trending": {
        "task": "app.socials.tasks.update_category_trending",
        "schedule": crontab(minute="0", hour="*/2"),  # Every 2 hours
        "options": {"queue": "social"},
    },
    # Analytics and cleanup tasks
    "update-feed-analytics": {
        "task": "app.socials.tasks.update_feed_analytics",
        "schedule": crontab(minute="0", hour="*/6"),  # Every 6 hours
        "options": {"queue": "analytics"},
    },
    "cleanup-old-feed-cache": {
        "task": "app.socials.tasks.cleanup_old_feed_cache",
        "schedule": crontab(hour="2", minute="30"),  # Daily at 2:30 AM
        "options": {"queue": "maintenance"},
    },
    # Notification cleanup
    "cleanup-old-notifications": {
        "task": "app.notifications.tasks.cleanup_old_notifications",
        "schedule": crontab(hour="2", minute="0"),  # Daily at 2 AM
        "options": {"queue": "default"},
    },
    # Media processing tasks
    "cleanup-failed-media": {
        "task": "app.media.tasks.cleanup_failed_media",
        "schedule": crontab(hour="3", minute="0"),  # Daily at 3 AM
        "options": {"queue": "media"},
    },
    "cleanup-soft-deleted-media": {
        "task": "app.media.tasks.cleanup_soft_deleted_media",
        "schedule": crontab(hour="4", minute="0"),  # Daily at 4 AM
        "options": {"queue": "media"},
    },
    "update-media-analytics": {
        "task": "app.media.tasks.update_media_analytics",
        "schedule": crontab(minute="0", hour="*/4"),  # Every 4 hours
        "options": {"queue": "analytics"},
    },
    "expire-unpaid-orders": {
        "task": "app.orders.tasks.expire_unpaid_orders",
        "schedule": crontab(minute="0", hour="*/1"),  # Hourly
        "options": {"queue": "default"},
    },
    "expire-stale-inventory-reservations": {
        "task": "app.inventory.tasks.expire_stale_reservations",
        "schedule": crontab(minute="*/2"),  # Every 2 minutes (10-min reservation TTL)
        "options": {"queue": "default"},
    },
    "expire-abandoned-checkout-payments": {
        "task": "app.payments.tasks.expire_abandoned_checkout_payments",
        "schedule": crontab(minute="*/5"),  # Every 5 min -- 15-min abandonment window
        "options": {"queue": "default"},
    },
    "recompute-inventory-confidence-scores": {
        "task": "app.inventory.tasks.recompute_confidence_scores",
        # Every 6 hours -- recency decays over days
        "schedule": crontab(minute="0", hour="*/6"),
        "options": {"queue": "default"},
    },
    "settle-eligible-order-items": {
        "task": "app.wallet.tasks.settle_eligible_order_items",
        "schedule": crontab(minute="0", hour="*/1"),  # Hourly -- settlement hold is 12h
        "options": {"queue": "default"},
    },
    "expire-stale-fulfilment-allocations": {
        "task": "app.fulfilment.tasks.expire_stale_allocations",
        "schedule": crontab(minute="*/1"),  # Every minute -- 3-min response window
        "options": {"queue": "default"},
    },
    "expire-stale-buyer-approvals": {
        "task": "app.fulfilment.tasks.expire_stale_buyer_approvals",
        "schedule": crontab(minute="*/1"),  # Every minute -- 5-min 9.1 window
        "options": {"queue": "default"},
    },
    "recompute-seller-reliability-scores": {
        "task": "app.fulfilment.tasks.recompute_seller_reliability_scores",
        # Every 6 hours, same cadence as confidence
        "schedule": crontab(minute="0", hour="*/6"),
        "options": {"queue": "default"},
    },
    "recover-stuck-fulfilment-allocations": {
        "task": "app.fulfilment.tasks.recover_stuck_fulfilment_allocations",
        "schedule": crontab(minute="*/3"),  # Backstop sweep, 10-min deadline (14.3)
        "options": {"queue": "default"},
    },
    "recover-stuck-orders": {
        "task": "app.ops.tasks.recover_stuck_orders",
        # Generic 14.3 backstop over every worker above -- coarser than any
        # of their own tight intervals on purpose (it exists for when one
        # of those didn't run, not to duplicate them every cycle), while
        # still well inside the tightest real deadline (10 min).
        "schedule": crontab(minute="*/15"),
        "options": {"queue": "default"},
    },
    "attach-eligible-orders-to-delivery-runs": {
        "task": "app.deliveries.tasks.attach_eligible_orders",
        "schedule": crontab(minute="*/5"),  # 10.1
        "options": {"queue": "default"},
    },
    "close-delivery-runs-past-cutoff": {
        "task": "app.deliveries.tasks.close_runs_past_cutoff",
        "schedule": crontab(minute="*/10"),  # 10.2/10.3 -- cadence itself is ~2h
        "options": {"queue": "default"},
    },
    "notify-thin-volume-delivery-orders": {
        "task": "app.deliveries.tasks.notify_thin_volume_orders",
        "schedule": crontab(minute="*/10"),  # 10.3
        "options": {"queue": "default"},
    },
    # Server-driven re-engagement / reminders. All no-op unless
    # REENGAGEMENT_ENABLED is set (kill switch). Times are UTC; the market is
    # WAT (UTC+1), so these land mid-morning / evening locally. See
    # docs/REENGAGEMENT_NOTIFICATIONS_SPEC.md.
    "reengage-inactive-users": {
        "task": "app.notifications.reengagement.sweep_inactive_users",
        "schedule": crontab(hour="8", minute="0"),  # ~09:00 WAT, once daily
        "options": {"queue": "notifications"},
    },
    "reengage-abandoned-carts": {
        "task": "app.notifications.reengagement.sweep_abandoned_carts",
        "schedule": crontab(minute="*/20"),
        "options": {"queue": "notifications"},
    },
    "reengage-streak-at-risk": {
        "task": "app.notifications.reengagement.sweep_streak_at_risk",
        "schedule": crontab(hour="19", minute="0"),  # ~20:00 WAT, before midnight reset
        "options": {"queue": "notifications"},
    },
    "reengage-saved-item-sales": {
        "task": "app.notifications.reengagement.sweep_saved_item_sales",
        "schedule": crontab(hour="10", minute="0"),  # ~11:00 WAT, once daily
        "options": {"queue": "notifications"},
    },
    "reengage-fulfilment-reminders": {
        "task": "app.notifications.reengagement.sweep_fulfilment_reminders",
        "schedule": crontab(minute="*"),  # every minute -- 90s response horizon
        "options": {"queue": "notifications"},
    },
    "reengage-seller-weekly-digest": {
        "task": "app.notifications.reengagement.sweep_seller_weekly_digest",
        "schedule": crontab(day_of_week="1", hour="8", minute="0"),  # Mon ~09:00 WAT
        "options": {"queue": "notifications"},
    },
    # Second wave.
    "reengage-saved-item-stock": {
        "task": "app.notifications.reengagement.sweep_saved_item_stock",
        "schedule": crontab(hour="10", minute="30"),  # daily
        "options": {"queue": "notifications"},
    },
    "reengage-expiring-requests": {
        "task": "app.notifications.reengagement.sweep_expiring_requests",
        "schedule": crontab(minute="0", hour="*/2"),  # every 2h -- 24h horizon
        "options": {"queue": "notifications"},
    },
    "reengage-offers-waiting": {
        "task": "app.notifications.reengagement.sweep_requests_with_waiting_offers",
        "schedule": crontab(minute="0", hour="*/6"),  # every 6h
        "options": {"queue": "notifications"},
    },
    "reengage-followed-seller-new": {
        "task": "app.notifications.reengagement.sweep_followed_seller_new",
        "schedule": crontab(hour="9", minute="30"),  # daily, 24h product window
        "options": {"queue": "notifications"},
    },
    "reengage-out-of-stock-listings": {
        "task": "app.notifications.reengagement.sweep_out_of_stock_listings",
        "schedule": crontab(hour="7", minute="0"),  # daily, seller morning
        "options": {"queue": "notifications"},
    },
    "reengage-inactive-sellers": {
        "task": "app.notifications.reengagement.sweep_inactive_sellers",
        "schedule": crontab(hour="8", minute="30"),  # daily
        "options": {"queue": "notifications"},
    },
    "reengage-tier-almost-there": {
        "task": "app.notifications.reengagement.sweep_tier_almost_there",
        "schedule": crontab(hour="18", minute="0"),  # daily evening
        "options": {"queue": "notifications"},
    },
    "reengage-leaderboard-reset": {
        "task": "app.notifications.reengagement.sweep_leaderboard_reset",
        "schedule": crontab(
            day_of_week="0", hour="19", minute="0"
        ),  # Sun eve, pre-reset
        "options": {"queue": "notifications"},
    },
}
