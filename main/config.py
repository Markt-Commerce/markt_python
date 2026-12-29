from decouple import AutoConfig
from pathlib import Path
from urllib.parse import urlsplit

config = AutoConfig()


class Config:
    def __init__(self):
        # Environment
        self.ENV = config("ENV", default="development")

        # Database
        self.DB_HOST = config("DB_HOST", default="localhost")
        self.DB_PORT = config("DB_PORT", default=5432, cast=int)
        self.DB_USER = config("DB_USER", default="markt")
        self.DB_PASSWORD = config("DB_PASSWORD", default="markt123")
        self.DB_NAME = config("DB_NAME", default="markt_db")

        # Redis
        self.REDIS_HOST = config("REDIS_HOST", default="localhost")
        self.REDIS_PORT = config("REDIS_PORT", default=6379, cast=int)
        self.REDIS_DB = config("REDIS_DB", default=0, cast=int)

        # Auth
        self.SECRET_KEY = config("SECRET_KEY", default="dev-secret-key")
        self.SESSION_COOKIE_NAME = "markt_session"

        # Session/Cookie settings
        self.SESSION_COOKIE_SAMESITE = config("SESSION_COOKIE_SAMESITE", default="Lax")
        self.SESSION_COOKIE_SECURE = config(
            "SESSION_COOKIE_SECURE", default=False, cast=bool
        )

        # App
        self.BIND = config("BIND", default="127.0.0.1:8000")
        self.DEBUG = config("DEBUG", default=True, cast=bool)

        # CORS Configuration
        cors_origins = config(
            "ALLOWED_ORIGINS", default="http://localhost:3000,http://127.0.0.1:3000"
        )
        self.ALLOWED_ORIGINS = [origin.strip() for origin in cors_origins.split(",")]

        # Logging
        self.LOG_DIR = Path(config("LOG_DIR", default="logs"))
        self.LOG_LEVEL = config("LOG_LEVEL", default="INFO")

        # API Docs
        self.API_TITLE = config("API_TITLE", default="Markt API")
        self.API_VERSION = config("API_VERSION", default="v1")
        self.OPENAPI_VERSION = config("OPENAPI_VERSION", default="3.0.3")
        self.OPENAPI_URL_PREFIX = config("OPENAPI_URL_PREFIX", default="/api/v1")
        self.OPENAPI_SWAGGER_UI_PATH = config(
            "OPENAPI_SWAGGER_UI_PATH", default="/swagger-ui"
        )
        self.OPENAPI_SWAGGER_UI_URL = config(
            "OPENAPI_SWAGGER_UI_URL",
            default="https://cdn.jsdelivr.net/npm/swagger-ui-dist/",
        )

        # Payment Gateway Configuration (Paystack for Nigeria)
        # Proactive image moderation. Empty means uploads are not scanned,
        # which is the current state -- app.moderation is reactive (someone
        # reports, a human acts). Setting this to a provider name is the
        # single switch, and app/media/moderation.py is where one gets
        # implemented; it needs third-party credentials Markt does not have.
        self.IMAGE_MODERATION_PROVIDER = config("IMAGE_MODERATION_PROVIDER", default="")

        self.PAYSTACK_SECRET_KEY = config("PAYSTACK_SECRET_KEY", default="")
        self.PAYSTACK_PUBLIC_KEY = config("PAYSTACK_PUBLIC_KEY", default="")
        self.PAYMENT_CURRENCY = config("PAYMENT_CURRENCY", default="NGN")
        self.PAYMENT_GATEWAY = config("PAYMENT_GATEWAY", default="paystack")

        # Which payment architecture is live (Paystack compliance migration).
        #
        #   "escrow"   -- the original hold-and-release model: charge the buyer
        #                 in full at checkout, hold the money in Markt's own
        #                 balance, settle sellers/riders from the wallet ledger
        #                 after delivery.
        #   "handover" -- the model Paystack approved for Markt's LIVE account
        #                 (2026-12-11): the order is placed unpaid, the seller
        #                 fulfils and a rider delivers, and the buyer pays at
        #                 handover through a single Paystack charge that is
        #                 dynamically split to the seller's and rider's
        #                 subaccounts with Markt keeping the remainder. Markt
        #                 never holds customer funds; goods are released only
        #                 after the charge.success webhook confirms payment.
        #
        # Defaults to "escrow" so nothing changes until a deployment opts in.
        # The test server runs "handover" against Paystack TEST keys to validate
        # the whole flow before the live server is flipped over.
        self.PAYMENT_MODE = config("PAYMENT_MODE", default="escrow").strip().lower()

        # The rider account App Store and Play reviewers sign in with. They
        # cannot receive a code, so this phone number always gets the fixed
        # code below and nothing is sent. Both empty means there is no demo
        # account, which is the default everywhere but the box the store
        # builds point at.
        self.DELIVERY_DEMO_PHONE = config("DELIVERY_DEMO_PHONE", default="")
        self.DELIVERY_DEMO_OTP = config("DELIVERY_DEMO_OTP", default="")

        # How rider sign-in codes are sent: channel names in the order to
        # try them (see app/libs/otp_delivery.py). Email only by default, so
        # SMS is never attempted before a sender ID is approved and a key
        # is in place; production wants "sms,email".
        self.OTP_CHANNELS = config("OTP_CHANNELS", default="email")
        self.TERMII_API_KEY = config("TERMII_API_KEY", default="")
        # Must be a sender ID approved on the Termii dashboard.
        self.TERMII_SENDER_ID = config("TERMII_SENDER_ID", default="")
        self.TERMII_CHANNEL = config("TERMII_CHANNEL", default="dnd")
        # Per account: the Termii dashboard shows which one to use.
        self.TERMII_BASE_URL = config(
            "TERMII_BASE_URL", default="https://v3.api.termii.com"
        )

        # API Base URL for callbacks and redirects
        # For production: https://api.yourdomain.com
        # For development: http://localhost:8000
        # For staging: https://staging-api.yourdomain.com
        self.API_BASE_URL = config(
            "API_BASE_URL",
            default="http://localhost:8000" if self.ENV == "development" else "",
        )
        # This URL is handed to Paystack as the callback_url. If it is wrong,
        # the payment still succeeds -- the webhook credits the wallet
        # server-to-server -- but Paystack redirects the customer's browser to
        # an address that doesn't exist, so they see ERR_CONNECTION_REFUSED
        # after paying and have to navigate back to discover it worked.
        #
        # That failure is invisible from the server: nothing errors, nothing
        # logs, the money arrives. So say something loudly at startup instead of
        # letting it be found by a confused customer.
        self.API_BASE_URL_IS_UNREACHABLE = (
            not self.API_BASE_URL
            or "localhost" in self.API_BASE_URL
            or "127.0.0.1" in self.API_BASE_URL
        )

        # Socket.IO checks the Origin header against an allowlist. ALLOWED_ORIGINS
        # lists web frontends, but React Native's iOS WebSocket sends the
        # server's *own* URL as its Origin -- so the app's chat and notification
        # sockets were refused ("<api> is not an accepted origin") wherever the
        # API host was not also listed as a frontend. A client talking to the
        # server's own origin is same-origin; always allow it.
        api_origin = ""
        if self.API_BASE_URL:
            parsed = urlsplit(self.API_BASE_URL)
            if parsed.scheme and parsed.netloc:
                api_origin = f"{parsed.scheme}://{parsed.netloc}"
        self.SOCKET_ALLOWED_ORIGINS = self.ALLOWED_ORIGINS + (
            [api_origin]
            if api_origin and api_origin not in self.ALLOWED_ORIGINS
            else []
        )

        # Web app base URL for payment redirects
        # For production: https://marktcommerce.com/app
        # For development: http://localhost:3000
        self.WEB_APP_BASE_URL = config(
            "WEB_APP_BASE_URL",
            default=(
                "http://localhost:3000"
                if self.ENV == "development"
                else "https://marktcommerce.com/app"
            ),
        )

        # Mobile app deep link scheme for payment redirects (e.g. markt://)
        self.MOBILE_APP_SCHEME = config("MOBILE_APP_SCHEME", default="markt://")

        # Admin console (the separate mark_admin_nextjs app). Staff sign in
        # here and accept invites; the invite email's link is built from this.
        self.ADMIN_CONSOLE_BASE_URL = config(
            "ADMIN_CONSOLE_BASE_URL",
            default=(
                "http://localhost:3001"
                if self.ENV == "development"
                else "https://admin.marktcommerce.com"
            ),
        ).rstrip("/")

        # How long an admin invite link stays valid.
        self.ADMIN_INVITE_TTL_HOURS = config(
            "ADMIN_INVITE_TTL_HOURS", default=72, cast=int
        )

        # Bootstrap super admin (env-seed). When both email and password are
        # set and NO admin exists yet, one super_admin is created at startup
        # (and by `flask seed-admin`, which CI can run with GitHub secrets).
        # Idempotent: a no-op the moment any admin exists, so it is safe to
        # leave configured. See app/admin/provisioning.ensure_bootstrap_admin.
        self.BOOTSTRAP_SUPERADMIN_EMAIL = config(
            "BOOTSTRAP_SUPERADMIN_EMAIL", default=""
        )
        self.BOOTSTRAP_SUPERADMIN_PASSWORD = config(
            "BOOTSTRAP_SUPERADMIN_PASSWORD", default=""
        )
        self.BOOTSTRAP_SUPERADMIN_USERNAME = config(
            "BOOTSTRAP_SUPERADMIN_USERNAME", default=""
        )

        # AWS Configuration
        self.AWS_ACCESS_KEY = config("AWS_ACCESS_KEY", default="")
        self.AWS_SECRET_KEY = config("AWS_SECRET_KEY", default="")
        self.AWS_REGION = config("AWS_REGION", default="us-east-1")
        self.AWS_S3_BUCKET = config("AWS_S3_BUCKET", default="markt-media")
        self.CDN_DOMAIN = config("CDN_DOMAIN", default="")
        # Local/demo only: serve media keys from a plain HTTP origin (e.g. the
        # nginx container in docker-compose.demo.yml) instead of S3/CDN. Takes
        # precedence over CDN_DOMAIN when set; leave empty everywhere else.
        self.MEDIA_BASE_URL = config("MEDIA_BASE_URL", default="").rstrip("/")

        # Email Configuration (Resend)
        self.RESEND_API_KEY = config("RESEND_API_KEY", default="")
        self.RESEND_FROM_EMAIL = config(
            "RESEND_FROM_EMAIL", default="noreply@markt.com"
        )
        self.RESEND_FROM_NAME = config("RESEND_FROM_NAME", default="Markt")
        # Sender identities are deliberately separate so mailbox providers and
        # customers can distinguish receipts/alerts from community mail. Each
        # falls back to the legacy sender for a painless rollout.
        self.RESEND_TRANSACTIONAL_FROM_EMAIL = config(
            "RESEND_TRANSACTIONAL_FROM_EMAIL", default=self.RESEND_FROM_EMAIL
        )
        self.RESEND_TRANSACTIONAL_FROM_NAME = config(
            "RESEND_TRANSACTIONAL_FROM_NAME", default=self.RESEND_FROM_NAME
        )
        self.RESEND_NOTIFICATION_FROM_EMAIL = config(
            "RESEND_NOTIFICATION_FROM_EMAIL", default=self.RESEND_FROM_EMAIL
        )
        self.RESEND_NOTIFICATION_FROM_NAME = config(
            "RESEND_NOTIFICATION_FROM_NAME", default=self.RESEND_FROM_NAME
        )
        self.RESEND_MARKETING_FROM_EMAIL = config(
            "RESEND_MARKETING_FROM_EMAIL", default=self.RESEND_FROM_EMAIL
        )
        self.RESEND_MARKETING_FROM_NAME = config(
            "RESEND_MARKETING_FROM_NAME", default=self.RESEND_FROM_NAME
        )
        self.EMAIL_REPLY_TO = config("EMAIL_REPLY_TO", default="")
        self.EMAIL_UNSUBSCRIBE_URL = config("EMAIL_UNSUBSCRIBE_URL", default="")

        # Build Redis URL
        REDIS_URL = f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/{self.REDIS_DB}"

        # Celery Configuration
        self.CELERY_BROKER_URL = config("CELERY_BROKER_URL", default=REDIS_URL)
        self.CELERY_RESULT_BACKEND = config("CELERY_RESULT_BACKEND", default=REDIS_URL)
        self.CELERY_TASK_SERIALIZER = "json"
        self.CELERY_RESULT_SERIALIZER = "json"
        self.CELERY_ACCEPT_CONTENT = ["json"]
        self.CELERY_TIMEZONE = "UTC"
        self.CELERY_TASK_TRACK_STARTED = True
        self.CELERY_TASK_TIME_LIMIT = 30 * 60  # 30 minutes
        self.CELERY_TASK_SOFT_TIME_LIMIT = 25 * 60  # 25 minutes (grace period)
        self.CELERY_WORKER_PREFETCH_MULTIPLIER = 1  # Better for long-running tasks
        self.CELERY_TASK_ACKS_LATE = True  # Acknowledge after completion
        self.CELERY_WORKER_DISABLE_RATE_LIMITS = False
        self.CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP = True

        self.UNPAID_ORDER_EXPIRY_HOURS = config(
            "UNPAID_ORDER_EXPIRY_HOURS", default=48, cast=int
        )
        self.PLATFORM_COMMISSION_RATE = config(
            "PLATFORM_COMMISSION_RATE", default=0.10, cast=float
        )
        # 11.1 / Phase 0: seller payout is eligible this long after POD,
        # not immediately.
        self.SETTLEMENT_HOLD_HOURS = config(
            "SETTLEMENT_HOLD_HOURS", default=12, cast=int
        )

        # --- Social sign-in -------------------------------------------------
        # Every one of these is an *audience* we accept identity tokens for.
        # A token is only trusted if its `aud` matches one of them, which is
        # what stops a token minted for another app being replayed at us.
        #
        # Google issues a separate client id per platform, and the id in the
        # token's `aud` is the one belonging to the platform that signed in --
        # so all three are accepted here, not just the web one. The web client
        # id is also what the mobile app passes as `webClientId` to get an
        # idToken at all.
        self.GOOGLE_WEB_CLIENT_ID = config("GOOGLE_WEB_CLIENT_ID", default="")
        self.GOOGLE_IOS_CLIENT_ID = config("GOOGLE_IOS_CLIENT_ID", default="")
        self.GOOGLE_ANDROID_CLIENT_ID = config("GOOGLE_ANDROID_CLIENT_ID", default="")

        # Apple's `aud` is the app's bundle identifier for a native iOS
        # sign-in, and the Services ID for a web/Android one. Both accepted.
        self.APPLE_BUNDLE_ID = config("APPLE_BUNDLE_ID", default="")
        self.APPLE_SERVICES_ID = config("APPLE_SERVICES_ID", default="")

        # --- Markt Business --------------------------------------------------
        # The one place these are read. Clients never decide for themselves:
        # they fetch GET /api/v1/business/config, which is built from these by
        # app.business.features.
        #
        # BUSINESS_SUBSCRIPTIONS_ENABLED off means the is_business tag is free
        # to anyone who sets up a business profile, and every subscription
        # page and badge is hidden. On means the tag only counts while the
        # account holds an active subscription (app.business.entitlements).
        self.BUSINESS_MODE_ENABLED = config(
            "BUSINESS_MODE_ENABLED", default=True, cast=bool
        )
        self.BUSINESS_REGISTRATION_ENABLED = config(
            "BUSINESS_REGISTRATION_ENABLED", default=True, cast=bool
        )
        self.BUSINESS_DISCOVERY_ENABLED = config(
            "BUSINESS_DISCOVERY_ENABLED", default=True, cast=bool
        )
        self.BUSINESS_PROCUREMENT_ENABLED = config(
            "BUSINESS_PROCUREMENT_ENABLED", default=True, cast=bool
        )
        self.BUSINESS_SUBSCRIPTIONS_ENABLED = config(
            "BUSINESS_SUBSCRIPTIONS_ENABLED", default=False, cast=bool
        )
        self.BUSINESS_VERIFICATION_ENABLED = config(
            "BUSINESS_VERIFICATION_ENABLED", default=False, cast=bool
        )

    @property
    def GOOGLE_AUDIENCES(self) -> list:
        """Client ids we accept a Google token for. Empty entries dropped so an
        unset variable can never widen the check to 'any audience'."""
        return [
            c
            for c in (
                self.GOOGLE_WEB_CLIENT_ID,
                self.GOOGLE_IOS_CLIENT_ID,
                self.GOOGLE_ANDROID_CLIENT_ID,
            )
            if c
        ]

    @property
    def APPLE_AUDIENCES(self) -> list:
        return [c for c in (self.APPLE_BUNDLE_ID, self.APPLE_SERVICES_ID) if c]

    @property
    def SQLALCHEMY_DATABASE_URI(self):
        return f"postgresql+psycopg2://{self.DB_USER}:{self.DB_PASSWORD}@{self.DB_HOST}:{self.DB_PORT}/{self.DB_NAME}"

    @property
    def CELERY_CONFIG(self):
        """Explicit config dict for Celery"""
        return {
            "broker_url": self.CELERY_BROKER_URL,
            "result_backend": self.CELERY_RESULT_BACKEND,
            "task_serializer": self.CELERY_TASK_SERIALIZER,
            "result_serializer": self.CELERY_RESULT_SERIALIZER,
            "accept_content": self.CELERY_ACCEPT_CONTENT,
            "timezone": self.CELERY_TIMEZONE,
            "task_track_started": self.CELERY_TASK_TRACK_STARTED,
            "task_time_limit": self.CELERY_TASK_TIME_LIMIT,
            "task_soft_time_limit": self.CELERY_TASK_SOFT_TIME_LIMIT,
            "worker_prefetch_multiplier": self.CELERY_WORKER_PREFETCH_MULTIPLIER,
            "task_acks_late": self.CELERY_TASK_ACKS_LATE,
            "worker_disable_rate_limits": self.CELERY_WORKER_DISABLE_RATE_LIMITS,
            "broker_connection_retry_on_startup": self.CELERY_BROKER_CONNECTION_RETRY_ON_STARTUP,
            "task_routes": {
                "app.media.tasks.*": {"queue": "media"},
                "app.socials.tasks.*": {"queue": "social"},
                "app.notifications.tasks.*": {"queue": "notifications"},
            },
        }

    @property
    def PAYMENT_CONFIG(self):
        """Payment gateway configuration"""
        return {
            "gateway": self.PAYMENT_GATEWAY,
            "currency": self.PAYMENT_CURRENCY,
            "paystack": {
                "secret_key": self.PAYSTACK_SECRET_KEY,
                "public_key": self.PAYSTACK_PUBLIC_KEY,
            },
        }


settings = Config()
