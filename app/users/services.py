# python imports
import random
import re
import uuid
import logging
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

# package imports
from sqlalchemy.orm import joinedload
from sqlalchemy import func, and_, or_

# projects imports
from external.redis import redis_client
from external.database import db
from app.libs.session import session_scope
from app.libs.errors import (
    AuthError,
    NotFoundError,
    APIError,
    ConflictError,
    UnverifiedEmailError,
)
from app.libs.pagination import Paginator
from app.libs.geo import (
    RADIUS_LADDER_KM,
    bounding_box,
    haversine_km,
    is_valid_coordinate,
)
from app.libs.email_service import email_service

from app.products.models import Product
from app.socials.models import Post, PostStatus, Follow, ProductView
from .models import SocialAccount
from . import verification
from app.media.services import media_service
from app.media.models import Media, MediaVariantType, MediaVariant
from app.categories.models import Category, SellerCategory
from app.libs.errors import ValidationError
from app.orders.models import OrderItem

# app imports
from .models import User, Buyer, Seller, UserAddress, SellerVerificationStatus
from .schemas import shop_address_line
from .constants import (
    RESERVED_USERNAMES,
    PROFILE_SETUP_HREF,
    ADD_FIRST_PRODUCT_HREF,
    VERIFY_EMAIL_HREF,
    VIEW_ORDERS_HREF,
    CREATE_POST_HREF,
)

logger = logging.getLogger(__name__)

# How long to wait between last_active_at writes for a given user. The column
# feeds day-granularity re-engagement targeting, so a 15-minute throttle is
# plenty and keeps this off the hot path of every request/connect.
_LAST_ACTIVE_THROTTLE_SECONDS = 15 * 60


def touch_last_active(user_id: str) -> None:
    """Record meaningful user activity for re-engagement targeting.

    Throttled via a short-lived Redis key so repeated calls (every bootstrap,
    every socket connect) don't write on every hit. Best-effort: a failure here
    must never affect the request that triggered it.
    See docs/REENGAGEMENT_NOTIFICATIONS_SPEC.md.
    """
    if not user_id:
        return
    try:
        key = f"last_active_touch:{user_id}"
        # set(..., nx=True) returns True only when the key was absent, i.e. the
        # throttle window has elapsed -- so only then do we write the column.
        if not redis_client.set(
            key, "1", nx=True, ex=_LAST_ACTIVE_THROTTLE_SECONDS
        ):
            return
        with session_scope() as session:
            session.query(User).filter(User.id == user_id).update(
                {"last_active_at": datetime.utcnow()}, synchronize_session=False
            )
    except Exception as e:  # pragma: no cover - best-effort
        logger.debug("touch_last_active failed for %s: %s", user_id, e)


def _release_unverified_account(session, user) -> None:
    """Free an address held by an account that never proved it owns it.

    Only ever called for an account with `email_verified` false, which cannot
    sign in and cannot transact -- so there is nothing here worth preserving
    and nobody to ask. The profile rows go first because they hold foreign
    keys into users.

    Kept narrow on purpose: it deletes the identity and the two profile rows
    and nothing else. If an unverified account ever manages to acquire orders
    or a wallet, this raises rather than cascading, because deleting those is
    not a decision this function should be making.
    """
    from app.orders.models import Order

    if user.is_buyer:
        buyer = session.query(Buyer).filter_by(user_id=user.id).first()
        if buyer:
            has_orders = (
                session.query(Order).filter(Order.buyer_id == buyer.id).first()
                is not None
            )
            if has_orders:
                raise ConflictError("Email already registered")
            session.delete(buyer)

    if user.is_seller:
        seller = session.query(Seller).filter_by(user_id=user.id).first()
        if seller:
            session.query(SellerCategory).filter_by(seller_id=seller.id).delete()
            session.delete(seller)

    session.query(UserAddress).filter_by(user_id=user.id).delete()
    session.delete(user)
    session.flush()


def unique_username(session, seed: Optional[str]) -> str:
    """A free username derived from a display name or an email address.

    `username` is unique NOT NULL, but neither an OAuth provider nor the new
    first-screen registration gives us one -- so one has to be minted.
    Suffixed and retried on collision rather than trusting a single attempt:
    two people called "Ada Obi" will collide, and so will two ada@ addresses
    at different domains.
    """
    base = re.sub(r"[^a-zA-Z0-9_]", "", (seed or "").split("@")[0]) or "markt"
    base = base[:14].lower() or "markt"
    if len(base) < 3:
        base = f"{base}user"

    for _ in range(12):
        candidate = f"{base}{random.randint(1000, 9999)}"
        if not session.query(User).filter(User.username == candidate).first():
            return candidate

    # Vanishingly unlikely; a uuid tail is still better than raising at
    # someone mid sign-in.
    return f"{base}{uuid.uuid4().hex[:8]}"


def shop_slug_for(session, shop_name: str, seller_id=None) -> str:
    """A unique URL slug for a shop name.

    `shop_slug` is a unique column that nothing ever wrote -- registration
    left it NULL for every seller ever created, so no shop had a canonical
    URL. Postgres allows many NULLs in a unique column, which is why this
    never surfaced as an error.
    """
    base = re.sub(r"[^a-z0-9]+", "-", (shop_name or "").lower()).strip("-")[:90]
    if len(base) < 2:
        base = "shop"

    for attempt in range(12):
        candidate = base if attempt == 0 else f"{base}-{random.randint(100, 9999)}"
        clash = session.query(Seller).filter(Seller.shop_slug == candidate).first()
        if not clash or (seller_id is not None and clash.id == seller_id):
            return candidate

    return f"{base}-{uuid.uuid4().hex[:8]}"


class AuthService:
    @staticmethod
    def register_user(data):
        """Create the account from whatever the first screen collected.

        Everything except email, password and role is optional now. The
        profile is filled in afterwards through the authenticated PATCH
        endpoints -- see app/users/onboarding.py for why the order changed.
        """
        with session_scope() as session:
            # An address is only *taken* once someone has proved they own it.
            #
            # Creating the account before verification is the standard shape --
            # the code has to attach to something, and holding a half-finished
            # signup only in memory is what made closing the app lose
            # everything. The risk it introduces is squatting: sign up with
            # someone else's address and they can never register.
            #
            # This closes that. An existing account that never verified has no
            # claim on the address, so the person arriving now takes it. They
            # lose nothing either way: an unverified account cannot sign in
            # (login refuses it) and cannot transact (see verified_required).
            #
            # A verified account is untouchable, which is the case that
            # matters.
            existing = session.query(User).filter(User.email == data["email"]).first()
            if existing:
                if existing.email_verified or existing.deleted_at is not None:
                    raise ConflictError("Email already registered")
                logger.info(
                    "Reclaiming unverified account %s for %s",
                    existing.id,
                    data["email"],
                )
                _release_unverified_account(session, existing)

            # A client that chose a username must still get it, and must still
            # be told when it is taken. One that sent none gets a minted one.
            username = (data.get("username") or "").strip()
            if username:
                if session.query(User).filter(User.username == username).first():
                    raise ConflictError("Username already taken")
            else:
                username = unique_username(session, data["email"])

            # Create user
            user = User(
                email=data["email"],
                username=username,
                phone_number=data.get("phone_number"),
                is_buyer=(data["account_type"] == "buyer"),
                is_seller=(data["account_type"] == "seller"),
            )
            user.set_password(data["password"])  # Set password at user level
            session.add(user)
            session.flush()

            # Create address
            if data.get("address"):
                address = UserAddress(user_id=user.id, **data["address"])
                session.add(address)

            # Create the role's profile row, empty if the details have not been
            # asked for yet. The row has to exist either way: `is_buyer` with
            # no Buyer row is the state every "Buyer account not found" bug
            # comes from, and the PATCH endpoints need something to update.
            buyer_data = data.get("buyer_data") or {}
            seller_data = data.get("seller_data") or {}

            if data["account_type"] == "buyer":
                buyer = Buyer(
                    user_id=user.id,
                    buyername=buyer_data.get("buyername"),
                    shipping_address=buyer_data.get("shipping_address"),
                )
                session.add(buyer)
            else:
                shop_name = seller_data.get("shop_name")
                seller = Seller(
                    user_id=user.id,
                    shop_name=shop_name,
                    description=seller_data.get("description"),
                    policies=seller_data.get("policies", {}),
                    # Only once there is a name to derive it from; the shop
                    # screen sets it later otherwise.
                    shop_slug=shop_slug_for(session, shop_name) if shop_name else None,
                )
                session.add(seller)
                session.flush()  # Get the seller ID

                # Handle category relationships
                if seller_data.get("category_ids"):
                    for idx, category_id in enumerate(seller_data["category_ids"]):
                        # Verify category exists
                        category = session.query(Category).get(category_id)
                        if not category:
                            raise ValidationError(f"Category {category_id} not found")

                        # Create seller category relationship
                        seller_category = SellerCategory(
                            seller_id=seller.id,
                            category_id=category_id,
                            is_primary=(idx == 0),  # First category is primary
                        )
                        session.add(seller_category)

            # Explicitly set current_role during registration
            user.current_role = data["account_type"]
            UserService._cache_current_role(user.id, user.current_role)

            session.commit()

            email = user.email

        # Outside the transaction, and deliberately best-effort: the code is
        # sent here so it is waiting when the verification screen opens, but a
        # mail outage must not destroy an account that is already committed.
        # The verification screen can always resend.
        AuthService.try_send_email_verification(email)
        return user

    @staticmethod
    def try_send_email_verification(email: str) -> bool:
        """send_email_verification, but a failure is logged rather than raised.

        For the paths where the code is a convenience -- sent alongside
        something else that has already succeeded -- rather than the thing the
        caller asked for.
        """
        try:
            return AuthService.send_email_verification(email)
        except Exception as e:  # noqa: BLE001 - deliberately swallowed
            logger.warning("Could not send verification code to %s: %s", email, e)
            return False

    @staticmethod
    def login_user(email, password, account_type=None):
        with session_scope() as session:
            user = session.query(User).filter(User.email == email).first()
            # Deleted accounts are indistinguishable from non-existent ones
            # here on purpose -- "Invalid credentials" rather than confirming
            # that an account once existed at this address.
            if not user or user.deleted_at or not user.check_password(password):
                raise AuthError("Invalid credentials")

            # An admin ban or suspension blocks sign-in with a clear reason
            # (the loaders in main.setup also enforce it on live sessions).
            if user.banned_at:
                raise AuthError("Account is banned")
            if user.suspended_at:
                raise AuthError("Account is suspended")

            # Check if user is active
            if not user.is_active:
                raise AuthError("Account is deactivated")

            # Intelligent login: if account_type not provided, use current_role or default
            if account_type is None:
                # Use current_role if set, otherwise determine based on available accounts
                if hasattr(user, "_current_role") and user._current_role:
                    account_type = user._current_role
                elif user.is_buyer and user.is_seller:
                    # If user has both accounts, default to buyer
                    account_type = "buyer"
                elif user.is_buyer:
                    account_type = "buyer"
                elif user.is_seller:
                    account_type = "seller"
                else:
                    # Neither role. This raised "No valid account type
                    # found" -- a 401 with nothing the person holding the
                    # phone can do about it, on an account that is perfectly
                    # valid and simply has not been asked yet whether it is
                    # buying or selling.
                    #
                    # Signing in through Google or Apple creates exactly
                    # this: the provider proves the address, the app then
                    # asks for a role, and anything that interrupts it in
                    # between -- a killed app, a failed request, a flat
                    # battery -- left an account that could never be logged
                    # into again. There is no recovery path, because every
                    # way to add a role needs a session and a session is
                    # what this refused to issue.
                    #
                    # So: sign them in. The profile that comes back says
                    # `next_step: "choose_role"`, and the client finishes
                    # what it started. Nothing here is reachable without the
                    # password, which is the thing login is checking.
                    account_type = None

            # Validate the account type
            if account_type is None:
                # Roleless: nothing to validate. Everything that needs a role
                # checks for one itself.
                pass
            elif account_type == "buyer":
                if not user.is_buyer:
                    raise AuthError("Buyer account not found")

                # Check if buyer account is active
                buyer = session.query(Buyer).filter_by(user_id=user.id).first()
                if not buyer:
                    raise AuthError("Buyer account not found")
                if not buyer.is_active:
                    raise AuthError("Buyer account is deactivated")

            elif account_type == "seller":
                if not user.is_seller:
                    raise AuthError("Seller account not found")

                # Check if seller account is active
                seller = session.query(Seller).filter_by(user_id=user.id).first()
                if not seller:
                    raise AuthError("Seller account not found")
                if not seller.is_active:
                    raise AuthError("Seller account is deactivated")
            else:
                raise AuthError("Invalid account type")

            # Signing in with an account that never verified is not an error,
            # it is an unfinished signup. Someone who closed the app before
            # entering the code has no way back in otherwise -- the old
            # response told them to "use the email verification endpoint",
            # which is not a thing anyone holding a phone can do.
            #
            # So the route sends a fresh code off the back of this and the
            # client shows the code screen. The send lives there rather than
            # here because it opens its own session and commits -- doing that
            # inside this transaction is how you get a half-written login.
            if not user.email_verified:
                raise UnverifiedEmailError(
                    "Your email address hasn't been verified yet.",
                    payload={"email": user.email},
                )

            # Update current_role and last login timestamp.
            #
            # Only when there is one: the setter rejects None (and rejects a
            # role the account does not hold), so a roleless sign-in has
            # nothing to record here. It picks one on the next screen, and
            # create-buyer/create-seller set it then.
            if account_type is not None:
                user.current_role = account_type
                UserService._cache_current_role(user.id, user.current_role)
            try:
                # Update last login time for session management on frontend
                from datetime import datetime

                user.last_login_at = datetime.utcnow()
                session.commit()
            except Exception as e:
                logger.warning(f"Failed to update last_login_at for {user.id}: {e}")
            return user

    @staticmethod
    def initiate_password_reset(email):
        """Initiate password reset process by sending reset code via email"""
        with session_scope() as session:
            user = session.query(User).filter(User.email == email).first()
            if not user:
                # Don't reveal if email exists or not for security
                logger.info(f"Password reset requested for non-existent email: {email}")
                return True

            # Generate reset code
            reset_code = str(random.randint(100000, 999999))

            # Store reset code in Redis (10 minutes expiration)
            redis_client.store_recovery_code(email, reset_code, expires_in=600)

            # Send password reset email
            try:
                success = email_service.send_password_reset_email(
                    email=user.email,
                    reset_code=reset_code,
                    username=user.username,
                )

                if not success:
                    # Clean up Redis if email fails
                    redis_client.delete_recovery_code(user.email)
                    logger.error(f"Failed to send password reset email to {user.email}")
                    raise AuthError("Failed to send password reset email")

                logger.info(f"Password reset email sent successfully to {user.email}")
                return True

            except Exception as e:
                # Clean up Redis if email fails
                redis_client.delete_recovery_code(user.email)
                logger.error(
                    f"Error sending password reset email to {user.email}: {str(e)}"
                )
                raise AuthError("Failed to send password reset email")

    @staticmethod
    def confirm_password_reset(email, code, new_password):
        if not redis_client.verify_recovery_code(email, code):
            raise AuthError("Invalid or expired code")

        with session_scope() as session:
            user = session.query(User).filter(User.email == email).first()
            if not user:
                raise AuthError("User not found")

            user.set_password(new_password)

            redis_client.delete_recovery_code(email)
            return True

    @staticmethod
    def generate_verification_code():
        """A 6-digit code from a cryptographically secure source.

        See app/users/verification.py: this used `random.randint`, a Mersenne
        Twister, whose state is recoverable from enough outputs. Fine for
        shuffling a feed, not for a credential.
        """
        return verification.generate_code()

    @staticmethod
    def send_email_verification(email: str):
        """Send email verification code to user by email address"""
        with session_scope() as session:
            user = session.query(User).filter(User.email == email).first()
            if not user:
                raise AuthError("User not found")

            if user.email_verified:
                raise AuthError("Email already verified")

            # Refuse before generating: an unlimited resend is a free way to
            # use Markt's mail quota to send someone email they did not ask for.
            verification.assert_can_send(user.email)

            # Generate verification code
            verification_code = AuthService.generate_verification_code()

            # Store verification code in Redis (10 minutes expiration)
            redis_client.store_verification_code(
                user.email, verification_code, expires_in=600
            )

            # Send verification email
            success = email_service.send_verification_email(
                email=user.email,
                verification_code=verification_code,
                username=user.username,
            )

            if not success:
                # Clean up Redis if email fails
                redis_client.delete_verification_code(user.email)
                raise AuthError("Failed to send verification email")

            # Only counted once the mail actually went out, so a provider
            # outage does not burn the user's hourly allowance.
            verification.record_send(user.email)

            return True

    @staticmethod
    def verify_email(email: str, verification_code: str):
        """Verify user email with code"""
        with session_scope() as session:
            user = session.query(User).filter(User.email == email).first()
            if not user:
                raise AuthError("User not found")

            if user.email_verified:
                raise AuthError("Email already verified")

            # A 6-digit code with unlimited attempts is a 1-in-a-million guess
            # repeated as fast as requests can be sent. Nothing counted before.
            verification.assert_can_attempt(user.email)

            if not redis_client.verify_verification_code(user.email, verification_code):
                remaining = verification.record_failure(user.email)
                raise AuthError(
                    "That code isn't right."
                    + (
                        f" {remaining} attempt{'s' if remaining != 1 else ''} left."
                        if remaining
                        else " Please request a new one."
                    )
                )

            # Mark email as verified
            user.email_verified = True

            # Clean up verification code from Redis
            redis_client.delete_verification_code(user.email)
            # Counters cleared so a later email change starts fresh.
            verification.clear(user.email)

            # Returned rather than True: the route issues this account's
            # credentials off the back of it, because this is the moment the
            # account becomes usable.
            return user


class SocialAuthService:
    """Sign-in with a verified third-party identity.

    The token is verified before anything here runs (app/users/oauth.py); this
    decides which Markt account a verified identity belongs to.

    Three cases, in priority order:

    1. **Known identity** -- (provider, sub) already linked. Sign that user in.
       Checked first so a user who changed their email still lands on their own
       account.
    2. **Email collision** -- no link yet, but the address belongs to an
       existing account. Auto-linked *only* when the provider asserts the email
       is verified. If it does not, we refuse with 409 and make them prove
       ownership with their password. An unverified provider email is an
       account-takeover vector: sign up to that provider with someone else's
       address and you would inherit their Markt account.
    3. **New user** -- create the account, with no password. `password_hash` is
       already nullable, so an OAuth-only user needs no placeholder secret.
    """

    PROVIDERS = ("google", "apple")

    @staticmethod
    def _unique_username(session, seed: Optional[str]) -> str:
        """Kept as an alias: this was a SocialAuthService detail until email
        registration needed the same thing."""
        return unique_username(session, seed)

    @staticmethod
    def authenticate(identity: Dict[str, Any], *, name_hint: Optional[str] = None):
        """Return (user, created) for a verified provider identity."""
        provider = identity["provider"]
        if provider not in SocialAuthService.PROVIDERS:
            raise ValidationError(f"Unsupported provider: {provider}")

        sub = identity["sub"]
        email = (identity.get("email") or "").strip().lower() or None
        # Apple sends the name once, beside the token, never inside it.
        display_name = identity.get("name") or name_hint

        with session_scope() as session:
            # 1. Known identity.
            link = (
                session.query(SocialAccount)
                .filter_by(provider=provider, provider_sub=sub)
                .first()
            )
            if link:
                link.last_used_at = datetime.utcnow()
                user = session.query(User).get(link.user_id)
                if not user:
                    # The account was deleted but the link outlived it. Treat
                    # the identity as new rather than 500-ing on a dangling row.
                    session.delete(link)
                else:
                    user.last_login_at = datetime.utcnow()
                    session.flush()
                    return user, False

            # 2. Email collision.
            if email:
                existing = session.query(User).filter(User.email == email).first()
                if existing:
                    if not identity.get("email_verified"):
                        raise ConflictError(
                            "An account already uses that email. Sign in with "
                            "your password to connect this provider."
                        )
                    session.add(
                        SocialAccount(
                            user_id=existing.id,
                            provider=provider,
                            provider_sub=sub,
                            email_at_link=email,
                            name_at_link=display_name,
                            email_verified_at_link=True,
                            last_used_at=datetime.utcnow(),
                        )
                    )
                    existing.last_login_at = datetime.utcnow()
                    # A provider that verified the address is better evidence
                    # than our own unfinished email loop.
                    existing.email_verified = True
                    session.flush()
                    return existing, False

            # 3. New user.
            if not email:
                # Every provider we support sends one; refusing beats inventing
                # a placeholder address that can never receive mail.
                raise ValidationError(
                    "That sign-in did not share an email address, which Markt "
                    "needs to create your account."
                )

            user = User(
                email=email,
                username=SocialAuthService._unique_username(
                    session, display_name or email
                ),
                # No password. This account signs in through the provider
                # until the user sets one.
                password_hash=None,
                email_verified=bool(identity.get("email_verified")),
            )
            session.add(user)
            session.flush()

            session.add(
                SocialAccount(
                    user_id=user.id,
                    provider=provider,
                    provider_sub=sub,
                    email_at_link=email,
                    name_at_link=display_name,
                    email_verified_at_link=bool(identity.get("email_verified")),
                    last_used_at=datetime.utcnow(),
                )
            )
            user.last_login_at = datetime.utcnow()
            session.flush()
            return user, True


class UserService:
    CURRENT_ROLE_CACHE_KEY = "user:current_role:{user_id}"
    CURRENT_ROLE_CACHE_TTL = 60 * 60 * 24  # 24 hours

    @staticmethod
    def _cache_current_role(user_id: str, role: Optional[str]):
        """Persist the user's current role in Redis for cross-session access."""
        if not role:
            return

        cache_key = UserService.CURRENT_ROLE_CACHE_KEY.format(user_id=user_id)
        try:
            redis_client.setex(cache_key, UserService.CURRENT_ROLE_CACHE_TTL, role)
        except Exception as exc:
            logger.debug("Failed to cache current role for %s: %s", user_id, exc)

    @staticmethod
    def _get_cached_current_role(user_id: str) -> Optional[str]:
        """Retrieve persisted current role from Redis if available."""
        cache_key = UserService.CURRENT_ROLE_CACHE_KEY.format(user_id=user_id)
        try:
            cached = redis_client.get(cache_key)
            if not cached:
                return None

            if isinstance(cached, bytes):
                cached = cached.decode("utf-8")

            if cached in {"buyer", "seller"}:
                return cached

            return None
        except Exception as exc:
            logger.debug("Failed to read cached current role for %s: %s", user_id, exc)
            return None

    @staticmethod
    def _clear_cached_current_role(user_id: str):
        """Remove cached current role (used when accounts are deactivated)."""
        cache_key = UserService.CURRENT_ROLE_CACHE_KEY.format(user_id=user_id)
        try:
            redis_client.delete(cache_key)
        except Exception as exc:
            logger.debug("Failed to clear cached current role for %s: %s", user_id, exc)

    @staticmethod
    def get_user_profile(user_id):
        with session_scope() as session:
            user = (
                session.query(User)
                .options(
                    joinedload(User.address),
                    joinedload(User.buyer_account),
                    joinedload(User.seller_account)
                    .joinedload(Seller.categories)
                    .joinedload(SellerCategory.category),
                )
                .get(user_id)
            )

            if not user:
                raise AuthError("User not found")

            return user

    @staticmethod
    def update_user_profile(user_id, data):
        with session_scope() as session:
            user = session.query(User).get(user_id)
            if not user:
                raise AuthError("User not found")

            if "username" in data:
                wanted = data["username"].strip()
                if wanted.lower() != (user.username or "").lower():
                    # Case-insensitive, and reserved names refused, so this
                    # cannot become a back door around check-username.
                    if wanted.lower() in {n.lower() for n in RESERVED_USERNAMES}:
                        raise ConflictError("This username is reserved")
                    taken = (
                        session.query(User)
                        .filter(
                            func.lower(User.username) == wanted.lower(),
                            User.id != user.id,
                        )
                        .first()
                    )
                    if taken:
                        raise ConflictError("Username already taken")
                    user.username = wanted

            if "phone_number" in data:
                user.phone_number = data["phone_number"]
            if "profile_picture" in data:
                user.profile_picture = data["profile_picture"]
            if "university" in data:
                # Handle university info update
                pass

            session.commit()

        UserService._maybe_emit_profile_completed(user_id)
        return user

    @staticmethod
    def _is_profile_complete(user) -> bool:
        """A profile counts as 'completed' for gamification once the user adds
        the optional-at-signup fields the app nudges them to fill: a phone
        number and a non-default profile picture."""
        if not user:
            return False
        has_phone = bool(user.phone_number and str(user.phone_number).strip())
        pic = user.profile_picture
        has_photo = bool(pic and pic != "default.jpg")
        return has_phone and has_photo

    @staticmethod
    def _maybe_emit_profile_completed(user_id):
        """Emit the profile.completed signal (idempotent +50) when the profile
        is complete. Safe to call after any profile update — the underlying
        award is granted at most once via ref_id=user_id."""
        try:
            with session_scope() as session:
                user = session.query(User).get(user_id)
                complete = UserService._is_profile_complete(user)
            if complete:
                from app.signals import profile_completed

                profile_completed.send("users", user_id=user_id)
        except Exception as e:
            logger.warning(f"gamification profile_completed emit failed: {e}")

    @staticmethod
    def update_buyer_profile(user_id, data):
        with session_scope() as session:
            buyer = session.query(Buyer).filter_by(user_id=user_id).first()
            if not buyer:
                raise AuthError("Buyer account not found")

            if "buyername" in data:
                buyer.buyername = data["buyername"]
            if "shipping_address" in data:
                buyer.shipping_address = data["shipping_address"]
            if "refund_preference" in data:
                buyer.refund_preference = data["refund_preference"]

            session.commit()

        UserService._maybe_emit_profile_completed(user_id)
        return buyer

    @staticmethod
    def update_seller_profile(user_id, data):
        with session_scope() as session:
            seller = session.query(Seller).filter_by(user_id=user_id).first()
            if not seller:
                raise AuthError("Seller account not found")

            if "shop_name" in data:
                seller.shop_name = data["shop_name"]
                # Registration no longer has a shop name to derive this from,
                # so the shop screen is where a slug first becomes possible.
                # Only minted once: a shop that renames keeps its URL, because
                # changing it silently breaks every link already shared.
                if not seller.shop_slug:
                    seller.shop_slug = shop_slug_for(
                        session, data["shop_name"], seller_id=seller.id
                    )
            if "description" in data:
                seller.description = data["description"]
            if "policies" in data:
                seller.policies = data["policies"]
            if "shop_address" in data:
                seller.shop_address = data["shop_address"]

            # Only written as a pair, and only when both are usable. A lone
            # latitude is not a location, and (0, 0) is what a failed geocode
            # looks like rather than a shop in the Gulf of Guinea.
            if "shop_latitude" in data and "shop_longitude" in data:
                lat, lng = data["shop_latitude"], data["shop_longitude"]
                if is_valid_coordinate(lat, lng):
                    seller.shop_latitude = lat
                    seller.shop_longitude = lng
                else:
                    raise ValidationError(
                        "That doesn't look like a valid shop location."
                    )

            # Handle category updates
            if "category_ids" in data:
                # Remove existing category relationships
                session.query(SellerCategory).filter_by(seller_id=seller.id).delete()

                # Add new category relationships
                for idx, category_id in enumerate(data["category_ids"]):
                    # Verify category exists
                    category = session.query(Category).get(category_id)
                    if not category:
                        raise ValidationError(f"Category {category_id} not found")

                    # Create seller category relationship
                    seller_category = SellerCategory(
                        seller_id=seller.id,
                        category_id=category_id,
                        is_primary=(idx == 0),  # First category is primary
                    )
                    session.add(seller_category)

            session.commit()

        UserService._maybe_emit_profile_completed(user_id)
        return seller

    @staticmethod
    def list_users(args):
        """Get paginated list of users with filters"""
        from sqlalchemy import or_

        query = User.query
        paginator = Paginator(
            query, page=args.get("page", 1), per_page=args.get("per_page", 20)
        )

        if "search" in args:
            search = f"%{args['search']}%"
            paginator.query = paginator.query.filter(
                or_(User.username.ilike(search), User.email.ilike(search))
            )

        result = paginator.paginate(args)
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
    def switch_role(user_id):
        with session_scope() as session:
            user = session.query(User).get(user_id)
            if not user:
                raise AuthError("User not found")

            # Verify user has both account types
            if not (user.is_buyer and user.is_seller):
                raise AuthError("User doesn't have both account types")

            # Determine previous role using cache first, then fall back to attribute defaults
            cached_role = UserService._get_cached_current_role(user.id)
            if cached_role:
                current_role = cached_role
                user._current_role = cached_role
            elif hasattr(user, "_current_role") and user._current_role:
                current_role = user._current_role
            else:
                current_role = "buyer" if user.is_buyer else "seller"
                user._current_role = current_role

            previous_role = current_role

            # Switch to the opposite role
            new_role = "seller" if previous_role == "buyer" else "buyer"
            user.current_role = new_role
            UserService._cache_current_role(user.id, user.current_role)

            session.commit()

            return {
                "success": True,
                "previous_role": previous_role,
                "current_role": user.current_role,
                "message": f"Successfully switched from {previous_role} to {user.current_role}",
                "user": user,
            }

    @staticmethod
    def check_username_availability(username):
        username_lower = username.lower()

        with session_scope() as session:
            # Check reserved names
            if username_lower in [name.lower() for name in RESERVED_USERNAMES]:
                return {"available": False, "message": "This username is reserved"}
            exists = session.query(
                session.query(User)
                .filter(func.lower(User.username) == username_lower)
                .exists()
            ).scalar()

            return {
                "available": not exists,
                "message": (
                    "Username is already taken" if exists else "Username available"
                ),
            }

    @staticmethod
    def user_exists(user_id: str) -> bool:
        """Check if a user exists"""
        try:
            with session_scope() as session:
                user = session.query(User).filter(User.id == user_id).first()
                return user is not None
        except Exception as e:
            logger.error(f"Error checking if user exists: {e}")
            return False

    @staticmethod
    def upload_profile_picture(user_id: str, file_stream, filename: str):
        """Upload and set user profile picture (idempotent: deletes old one)"""
        try:
            from io import BytesIO
            from app.media.models import MediaVariantType, Media
            from app.media.services import media_service
            from urllib.parse import urlparse

            # Ensure file_stream is BytesIO
            if not isinstance(file_stream, BytesIO):
                file_stream = BytesIO(file_stream.read())

            # 1. Delete old profile picture if it exists
            with session_scope() as session:
                user = session.query(User).get(user_id)
                if not user:
                    raise AuthError("User not found")

                if user.profile_picture:
                    # Extract storage_key from the URL
                    old_url = user.profile_picture
                    parsed = urlparse(old_url)
                    storage_key = parsed.path.lstrip("/")
                    old_media = (
                        session.query(Media).filter_by(storage_key=storage_key).first()
                    )
                    if old_media:
                        # Delete from S3
                        media_service.delete_media(old_media)
                        # Delete variants from DB
                        session.query(MediaVariant).filter_by(
                            media_id=old_media.id
                        ).delete()
                        # Delete media from DB
                        session.delete(old_media)
                        session.commit()
                        user.profile_picture = None
                        session.commit()

            # 2. Upload media using updated media service (returns only media object)
            media = media_service.upload_image(
                file_stream=file_stream,
                filename=filename,
                user_id=user_id,
                alt_text=f"Profile picture for user {user_id}",
                caption="Profile picture",
                is_profile_picture=True,
            )

            # 3. Update user profile picture with original URL (thumbnail will be set async)
            with session_scope() as session:
                user = session.query(User).get(user_id)
                if not user:
                    raise AuthError("User not found")
                user.profile_picture = media.get_url()  # Original URL for now
                session.commit()

            # A photo is often the final step to a complete profile — check now.
            UserService._maybe_emit_profile_completed(user_id)

            return {
                "success": True,
                "media": media,
                "profile_picture_url": user.profile_picture,
            }

        except Exception as e:
            logger.error(f"Failed to upload profile picture: {e}")
            raise AuthError(f"Failed to upload profile picture: {str(e)}")

    @staticmethod
    def upload_shop_banner(user_id: str, file_stream, filename: str):
        """Upload and set a shop's cover image (idempotent: replaces the old).

        Deliberately a near-twin of upload_profile_picture rather than a
        shared generic: the two differ in where the URL lands and what the
        old-media cleanup keys off, and folding them together would mean a
        branch on "which kind of image is this" inside every step.
        """
        from io import BytesIO
        from urllib.parse import urlparse

        if not isinstance(file_stream, BytesIO):
            file_stream = BytesIO(file_stream.read())

        with session_scope() as session:
            seller = session.query(Seller).filter_by(user_id=user_id).first()
            if not seller:
                raise AuthError("Seller account not found")

            # Drop the previous banner first so replacing one does not leak a
            # file in S3 and a row in media for every re-upload.
            if seller.banner_url:
                storage_key = urlparse(seller.banner_url).path.lstrip("/")
                old_media = (
                    session.query(Media).filter_by(storage_key=storage_key).first()
                )
                if old_media:
                    try:
                        media_service.delete_media(old_media)
                    except Exception as e:  # noqa: BLE001
                        # A stale object in S3 is not worth failing the
                        # upload the user is waiting on.
                        logger.warning("Could not delete old shop banner: %s", e)
                    session.query(MediaVariant).filter_by(
                        media_id=old_media.id
                    ).delete()
                    session.delete(old_media)
                seller.banner_url = None

        media = media_service.upload_image(
            file_stream=file_stream,
            filename=filename,
            user_id=user_id,
            alt_text="Shop banner",
            caption="Shop banner",
        )

        with session_scope() as session:
            seller = session.query(Seller).filter_by(user_id=user_id).first()
            if not seller:
                raise AuthError("Seller account not found")
            seller.banner_url = media.get_url()
            banner_url = seller.banner_url

        return {"success": True, "media": media, "banner_url": banner_url}

    @staticmethod
    def upsert_user_address(user_id: str, address_data: Dict[str, Any]) -> UserAddress:
        """Create or update the current user's address (used for logistics pickup locations)."""
        with session_scope() as session:
            user = session.query(User).get(user_id)
            if not user:
                raise NotFoundError("User not found")

            address = session.query(UserAddress).filter_by(user_id=user.id).first()
            if not address:
                address = UserAddress(user_id=user.id)
                session.add(address)

            for field, value in address_data.items():
                if hasattr(address, field):
                    setattr(address, field, value)

            session.flush()
            return address


class PublicProfileService:
    """Read-only public view of another user.

    Kept apart from UserService.get_user_profile, which returns the *owner's*
    view including email, phone and address. Two audiences, two shapes -- the
    thing that leaks PII is a single schema quietly serving both.
    """

    @staticmethod
    def get_public_profile(
        user_id: str, viewer_id: Optional[str] = None
    ) -> Dict[str, Any]:
        from app.socials.models import Follow, Post, PostStatus

        with session_scope() as session:
            user = session.query(User).get(user_id)
            # getattr: deleted_at ships on the account-deletion branch. A
            # deleted account must not be browsable once that lands.
            if not user or getattr(user, "deleted_at", None) is not None:
                raise NotFoundError("User not found")

            is_self = bool(viewer_id and viewer_id == user_id)

            if not user.is_active and not is_self:
                raise NotFoundError("User not found")

            # Counts are public here because they are already public in the
            # feed -- product cards carry the seller's follower_count today.
            # Hiding them on the profile would be inconsistent rather than
            # private.
            #
            # UserSettings.privacy_public_profile exists and defaults to False,
            # but nothing reads it. Gating on it as-written would hide every
            # profile by default, including sellers', which would break the
            # shop links this endpoint exists to serve. What it should actually
            # gate is a product decision, so it is left alone rather than given
            # invented semantics here.

            followers_count = (
                session.query(func.count(Follow.follower_id))
                .filter(Follow.followee_id == user_id)
                .scalar()
                or 0
            )
            following_count = (
                session.query(func.count(Follow.followee_id))
                .filter(Follow.follower_id == user_id)
                .scalar()
                or 0
            )
            posts_count = (
                session.query(func.count(Post.id))
                .filter(Post.user_id == user_id, Post.status == PostStatus.ACTIVE)
                .scalar()
                or 0
            )

            is_followed = False
            if viewer_id and not is_self:
                is_followed = (
                    session.query(Follow)
                    .filter_by(follower_id=viewer_id, followee_id=user_id)
                    .first()
                    is not None
                )

            shop = None
            seller = user.seller_account
            if seller and seller.is_active:
                products_count = (
                    session.query(func.count(Product.id))
                    .filter(
                        Product.seller_id == seller.id,
                        Product.status == Product.Status.ACTIVE,
                    )
                    .scalar()
                    or 0
                )
                avg_rating = None
                if seller.total_raters:
                    avg_rating = round(
                        (seller.total_rating or 0) / seller.total_raters, 2
                    )
                shop = {
                    "id": seller.id,
                    "shop_name": seller.shop_name,
                    "shop_slug": seller.shop_slug,
                    "description": seller.description,
                    "products_count": products_count,
                    "average_rating": avg_rating,
                    "total_raters": seller.total_raters or 0,
                    "verification_status": (
                        seller.verification_status.value
                        if seller.verification_status
                        else None
                    ),
                }

            return {
                "id": user.id,
                "username": user.username,
                "profile_picture": user.profile_picture,
                "is_seller": bool(user.is_seller),
                "joined_at": (user.created_at.isoformat() if user.created_at else None),
                "followers_count": followers_count,
                "following_count": following_count,
                "posts_count": posts_count,
                "is_followed": is_followed,
                "is_self": is_self,
                "shop": shop,
            }


class AccountService:
    @staticmethod
    def create_buyer_account(user_id, data):
        with session_scope() as session:
            user = session.query(User).get(user_id)
            if not user:
                raise AuthError("User not found")
            if user.is_buyer:
                raise AuthError("Buyer account already exists")

            buyer = Buyer(
                user_id=user.id,
                buyername=data["buyername"],
                shipping_address=data.get("shipping_address"),
            )

            if data.get("university"):
                # Handle university verification logic
                pass

            session.add(buyer)
            user.is_buyer = True

            # Ensure current_role is set if not already set, preferring cached value
            cached_role = UserService._get_cached_current_role(user.id)
            if cached_role:
                user._current_role = cached_role
            if not hasattr(user, "_current_role") or not user._current_role:
                # If user already has seller account, keep seller role
                # Otherwise set to buyer
                user.current_role = "seller" if user.is_seller else "buyer"
            UserService._cache_current_role(user.id, user.current_role)

            return buyer

    @staticmethod
    def create_seller_account(user_id, data):
        with session_scope() as session:
            user = session.query(User).get(user_id)
            if not user:
                raise AuthError("User not found")
            if user.is_seller:
                raise AuthError("Seller account already exists")

            # Seed the shop's location from the address the user already gave
            # us. A shop with no coordinates never appears in a proximity
            # search at all -- it only shows on the widest rungs -- and asking
            # a buyer who has already typed their address to type it again
            # just to open a shop is the kind of second ask that makes people
            # abandon. Editable afterwards in shop settings, and only used
            # when the stored pair is actually usable.
            address = session.query(UserAddress).filter_by(user_id=user.id).first()
            lat = getattr(address, "latitude", None)
            lng = getattr(address, "longitude", None)
            located = is_valid_coordinate(lat, lng)

            seller = Seller(
                user_id=user.id,
                shop_name=data["shop_name"],
                description=data["description"],
                policies=data.get("policies", {}),
                shop_slug=shop_slug_for(session, data["shop_name"]),
                shop_latitude=lat if located else None,
                shop_longitude=lng if located else None,
            )
            session.add(seller)
            session.flush()  # Get the seller ID

            # Handle category relationships
            if "category_ids" in data:
                for idx, category_id in enumerate(data["category_ids"]):
                    # Verify category exists
                    category = session.query(Category).get(category_id)
                    if not category:
                        raise ValidationError(f"Category {category_id} not found")

                    # Create seller category relationship
                    seller_category = SellerCategory(
                        seller_id=seller.id,
                        category_id=category_id,
                        is_primary=(idx == 0),  # First category is primary
                    )
                    session.add(seller_category)

            if data.get("university"):
                # Handle university verification logic
                pass

            session.add(seller)
            user.is_seller = True

            # Ensure current_role is set if not already set, preferring cached value
            cached_role = UserService._get_cached_current_role(user.id)
            if cached_role:
                user._current_role = cached_role
            if not hasattr(user, "_current_role") or not user._current_role:
                # If user already has buyer account, keep buyer role
                # Otherwise set to seller
                user.current_role = "buyer" if user.is_buyer else "seller"
            UserService._cache_current_role(user.id, user.current_role)

            return seller

    @staticmethod
    def submit_seller_application(user_id, data):
        """Apply to become a seller WITHOUT instant activation (#9).

        Unlike create_seller_account, this creates (or, after a rejection,
        re-opens) the shop in verification_status=PENDING with its documents and
        deliberately leaves user.is_seller False. The shop is activated only
        when an admin approves it (AdminSellerService.verify_seller). The
        applicant is notified that the application was received.
        """
        notify_user_id = None
        seller_id = None
        shop_name = None

        with session_scope() as session:
            user = session.query(User).get(user_id)
            if not user:
                raise AuthError("User not found")
            if user.is_seller:
                raise ConflictError("You already have an active seller account")

            existing = session.query(Seller).filter_by(user_id=user.id).first()
            if (
                existing
                and existing.verification_status == SellerVerificationStatus.PENDING
            ):
                raise ConflictError("Your seller application is already under review")

            documents = data.get("documents") or []

            # Seed the shop's location from the address the user already gave,
            # same as create_seller_account -- a shop with no coordinates never
            # shows in a proximity search.
            address = session.query(UserAddress).filter_by(user_id=user.id).first()
            lat = getattr(address, "latitude", None)
            lng = getattr(address, "longitude", None)
            located = is_valid_coordinate(lat, lng)

            if existing:
                # Re-application after a rejection: reuse the row rather than
                # leaving a stale rejected shell and creating a second shop.
                seller = existing
                seller.shop_name = data["shop_name"]
                seller.description = data["description"]
                seller.policies = data.get("policies") or {}
                seller.verification_documents = documents
                seller.verification_status = SellerVerificationStatus.PENDING
                seller.verification_note = None
                if located:
                    seller.shop_latitude = lat
                    seller.shop_longitude = lng
            else:
                seller = Seller(
                    user_id=user.id,
                    shop_name=data["shop_name"],
                    description=data["description"],
                    policies=data.get("policies") or {},
                    shop_slug=shop_slug_for(session, data["shop_name"]),
                    shop_latitude=lat if located else None,
                    shop_longitude=lng if located else None,
                    verification_status=SellerVerificationStatus.PENDING,
                    verification_documents=documents,
                )
                session.add(seller)
                session.flush()  # Get the seller ID for categories

                for idx, category_id in enumerate(data.get("category_ids") or []):
                    category = session.query(Category).get(category_id)
                    if not category:
                        raise ValidationError(f"Category {category_id} not found")
                    session.add(
                        SellerCategory(
                            seller_id=seller.id,
                            category_id=category_id,
                            is_primary=(idx == 0),
                        )
                    )

            # Deliberately NOT setting user.is_seller -- that is the whole point
            # of the gate. Activation happens on admin approval.
            session.flush()
            notify_user_id = user.id
            seller_id = seller.id
            shop_name = seller.shop_name

        # Post-commit: let the applicant know it's in the queue.
        try:
            from app.notifications.services import NotificationService
            from app.notifications.models import NotificationType

            NotificationService.create_notification(
                user_id=notify_user_id,
                notification_type=NotificationType.SELLER_APPLICATION_SUBMITTED,
                reference_type="seller",
                reference_id=str(seller_id),
                metadata_={
                    "message": (
                        "We've received your seller application and it's now "
                        "under review. We'll let you know once it's decided."
                    )
                },
            )
        except Exception:
            logger.exception(
                "Failed to notify user %s of seller application submission",
                notify_user_id,
            )

        return {
            "seller_id": seller_id,
            "shop_name": shop_name,
            "verification_status": SellerVerificationStatus.PENDING,
            "verification_note": None,
            "message": "Application submitted and under review.",
        }

    @staticmethod
    def deactivate_user(user_id: str) -> bool:
        """Deactivate a user account"""
        with session_scope() as session:
            user = session.query(User).get(user_id)
            if not user:
                raise NotFoundError("User not found")

            user.deactivate()
            session.commit()
            return True

    @staticmethod
    def activate_user(user_id: str) -> bool:
        """Activate a user account"""
        try:
            with session_scope() as session:
                user = session.query(User).filter(User.id == user_id).first()
                if not user:
                    raise NotFoundError("User not found")

                user.activate()
                session.commit()
                return True
        except Exception as e:
            logger.error(f"Failed to activate user: {str(e)}")
            return False

    @staticmethod
    def deactivate_buyer_account(user_id: str) -> bool:
        """Deactivate a buyer account"""
        try:
            with session_scope() as session:
                buyer = session.query(Buyer).filter_by(user_id=user_id).first()
                if not buyer:
                    raise NotFoundError("Buyer account not found")

                buyer.deactivate()
                session.commit()
                return True
        except Exception as e:
            logger.error(f"Failed to deactivate buyer account: {str(e)}")
            return False

    @staticmethod
    def activate_buyer_account(user_id: str) -> bool:
        """Activate a buyer account"""
        try:
            with session_scope() as session:
                buyer = session.query(Buyer).filter_by(user_id=user_id).first()
                if not buyer:
                    raise NotFoundError("Buyer account not found")

                buyer.activate()
                session.commit()
                return True
        except Exception as e:
            logger.error(f"Failed to activate buyer account: {str(e)}")
            return False

    @staticmethod
    def deactivate_seller_account(user_id: str) -> bool:
        """Deactivate a seller account"""
        try:
            with session_scope() as session:
                seller = session.query(Seller).filter_by(user_id=user_id).first()
                if not seller:
                    raise NotFoundError("Seller account not found")

                seller.deactivate()
                session.commit()
                return True
        except Exception as e:
            logger.error(f"Failed to deactivate seller account: {str(e)}")
            return False

    @staticmethod
    def activate_seller_account(user_id: str) -> bool:
        """Activate a seller account"""
        try:
            with session_scope() as session:
                seller = session.query(Seller).filter_by(user_id=user_id).first()
                if not seller:
                    raise NotFoundError("Seller account not found")

                seller.activate()
                session.commit()
                return True
        except Exception as e:
            logger.error(f"Failed to activate seller account: {str(e)}")
            return False


class AccountDeletionService:
    """In-app account deletion (Apple App Store Review Guideline 5.1.1(v)).

    Apple requires that an account created in the app can be *deleted* from
    inside the app -- deactivation is explicitly not enough. What that has to
    mean here is constrained by two things pulling in opposite directions:

    * Everything personal about the user must go.
    * Other people's records must stay intact. Deleting the User row outright
      would orphan or cascade away posts other users replied to, reviews
      products are rated on, chat threads the counterparty still needs, and
      order/transaction history there are financial-record reasons to keep.

    So the row survives as a tombstone with every personal field overwritten,
    and authorship is presented as "Deleted user". The account can never be
    signed into again: bearer tokens are stateless signed user ids (see
    app.libs.auth_tokens), so the loaders in main.setup reject any user whose
    deleted_at is set, and the password hash is destroyed regardless.

    Deletion is refused outright while the user still has money or open
    obligations in the system -- see check_blockers.
    """

    # Statuses that mean an order is still in flight and someone on the other
    # side of it is owed goods or money.
    OPEN_ORDER_STATUSES = (
        "pending_payment",
        "pending",
        "processing",
        "ready_for_delivery",
        "shipped",
    )

    @staticmethod
    def check_blockers(user_id: str) -> List[Dict[str, Any]]:
        """Reasons this account cannot be deleted yet.

        Returned to the client so the settings screen can explain the problem
        and link to the fix, rather than just failing the delete.
        """
        from app.orders.models import Order, OrderStatus
        from app.payments.models import Payment, PaymentStatus
        from app.wallet.models import WalletAccount

        blockers: List[Dict[str, Any]] = []

        with session_scope() as session:
            user = session.query(User).get(user_id)
            if not user:
                raise NotFoundError("User not found")

            funded = (
                session.query(WalletAccount)
                .filter(
                    WalletAccount.user_id == user_id,
                    WalletAccount.available_balance > 0,
                )
                .all()
            )
            for account in funded:
                blockers.append(
                    {
                        "code": "wallet_balance",
                        "message": (
                            f"You still have {account.currency} "
                            f"{account.available_balance:,.2f} in your wallet. "
                            "Withdraw it before deleting your account."
                        ),
                        "detail": {
                            "currency": account.currency,
                            "available_balance": round(account.available_balance, 2),
                        },
                    }
                )

            open_statuses = [
                status
                for status in OrderStatus
                if status.value in AccountDeletionService.OPEN_ORDER_STATUSES
            ]

            if user.buyer_account:
                open_buying = (
                    session.query(Order)
                    .filter(
                        Order.buyer_id == user.buyer_account.id,
                        Order.status.in_(open_statuses),
                    )
                    .count()
                )
                if open_buying:
                    blockers.append(
                        {
                            "code": "open_orders_buying",
                            "message": (
                                f"You have {open_buying} order(s) still in "
                                "progress. They must be delivered or "
                                "cancelled first."
                            ),
                            "detail": {"count": open_buying},
                        }
                    )

            if user.seller_account:
                open_selling = (
                    session.query(OrderItem)
                    .join(Order, OrderItem.order_id == Order.id)
                    .filter(
                        OrderItem.seller_id == user.seller_account.id,
                        Order.status.in_(open_statuses),
                    )
                    .count()
                )
                if open_selling:
                    blockers.append(
                        {
                            "code": "open_orders_selling",
                            "message": (
                                f"You have {open_selling} item(s) sold but not "
                                "yet delivered. Fulfil or cancel them first."
                            ),
                            "detail": {"count": open_selling},
                        }
                    )

            pending_payments = (
                session.query(Payment)
                .filter(
                    Payment.status == PaymentStatus.PENDING,
                    Payment.buyer_id
                    == (user.buyer_account.id if user.buyer_account else None),
                )
                .count()
                if user.buyer_account
                else 0
            )
            if pending_payments:
                blockers.append(
                    {
                        "code": "pending_payments",
                        "message": (
                            f"You have {pending_payments} payment(s) still "
                            "being confirmed. Try again shortly."
                        ),
                        "detail": {"count": pending_payments},
                    }
                )

        return blockers

    @staticmethod
    def delete_account(user_id: str, password: str) -> Dict[str, Any]:
        """Irreversibly anonymize the account and everything personal on it."""
        from app.notifications.models import Notification, PushToken
        from app.socials.models import Follow
        from app.cart.models import Cart

        blockers = AccountDeletionService.check_blockers(user_id)
        if blockers:
            raise ConflictError(
                blockers[0]["message"],
                payload={"blockers": blockers},
            )

        with session_scope() as session:
            user = session.query(User).get(user_id)
            if not user:
                raise NotFoundError("User not found")
            if user.deleted_at:
                raise ConflictError("This account has already been deleted")

            # Re-authenticate. Deletion is irreversible, so knowing the
            # password -- not merely holding a 30-day bearer token off a
            # possibly-unattended device -- is the bar.
            if not user.password_hash or not user.check_password(password):
                raise AuthError("Password is incorrect")

            deleted_at = datetime.utcnow()
            # The id is already opaque and non-personal, and reusing it keeps
            # the tombstone's unique columns unique without a lookup table.
            tombstone = user.id.replace("USR_", "").lower()

            user.email = f"deleted-{tombstone}@deleted.markt.invalid"
            user.username = f"deleted_user_{tombstone}"
            user.phone_number = None
            user.profile_picture = "default.jpg"
            user.email_verified = False
            user.is_active = False
            user.deactivated_at = deleted_at
            user.deleted_at = deleted_at
            # Destroy the credential outright rather than rotating it: there
            # must be no password that can ever open this account again.
            user.password_hash = None

            # Postal address and location are pure PII with nothing else
            # pointing at them -- delete rather than blank.
            session.query(UserAddress).filter_by(user_id=user_id).delete(
                synchronize_session=False
            )
            # Device push tokens must go immediately or a deleted user keeps
            # receiving notifications on their phone.
            session.query(PushToken).filter_by(user_id=user_id).delete(
                synchronize_session=False
            )
            session.query(Notification).filter_by(user_id=user_id).delete(
                synchronize_session=False
            )
            # The social graph is personal to this user and carries no value
            # for anyone else once the account is gone.
            session.query(Follow).filter(
                or_(Follow.follower_id == user_id, Follow.followee_id == user_id)
            ).delete(synchronize_session=False)

            if user.buyer_account:
                # An abandoned cart is private and worthless post-deletion.
                session.query(Cart).filter_by(buyer_id=user.buyer_account.id).delete(
                    synchronize_session=False
                )

            seller = user.seller_account
            if seller:
                # Bank details are the most sensitive data on the account and
                # there is no reason to keep any of it: settlement is already
                # blocked by the open-order check above.
                seller.payout_bank_code = None
                seller.payout_account_number = None
                seller.payout_account_name = None
                seller.paystack_subaccount_code = None
                seller.shop_address = None
                seller.shop_latitude = None
                seller.shop_longitude = None
                seller.shop_name = f"Deleted shop {tombstone}"
                seller.shop_slug = f"deleted-shop-{tombstone}"
                seller.description = None
                seller.is_active = False
                seller.deactivated_at = deleted_at

                # Nothing from a deleted seller should stay buyable. ARCHIVED
                # rather than DELETED so existing order items still resolve
                # the product they were bought from.
                session.query(Product).filter(
                    Product.seller_id == seller.id,
                    Product.status != Product.Status.DELETED,
                ).update({"status": Product.Status.ARCHIVED}, synchronize_session=False)

            session.flush()

        UserService._clear_cached_current_role(user_id)
        logger.info("Account %s deleted (anonymized) by owner request", user_id)

        return {
            "deleted": True,
            "user_id": user_id,
            "message": (
                "Your account has been deleted. Personal data has been removed."
            ),
        }


class ShopService:
    """Service for shop/seller discovery and search"""

    # How many shops inside the radius are ranked by true distance before
    # paginating. Distance ordering happens in Python, so this is the ceiling
    # on how much one browse request can read. 500 is far past what any
    # Nigerian city currently holds within 10 km, and the ladder only widens
    # when the narrower rungs came back empty.
    NEARBY_RANK_CAP = 500

    @staticmethod
    def _within_ladder(query, lat, lng, per_page):
        """Shops around a point, ranked by true distance, or (None, None).

        Two passes, and both are load-bearing:

        1. A bounding box, which a B-tree composite index can answer. This is
           the only part the database can do -- Haversine is not an indexable
           expression.
        2. The circle, in Python. A box is a *superset* of the circle it
           encloses: at the corners it reaches radius*sqrt(2), about 41%
           further. Skipping this pass reports a shop 12 km away as being
           "within 10 km", which is the kind of wrong that looks right.

        The ladder widens when a rung is too thin to fill a page, rather than
        stopping at the first rung that returns anything at all. One shop
        within 10 km and twenty more at 12 km should not render as a
        one-shop marketplace. It reports the rung it settled on so the UI can
        say which area it is showing instead of implying everything is close.
        """
        located = query.filter(
            Seller.shop_latitude.isnot(None),
            Seller.shop_longitude.isnot(None),
        )

        widest = None
        for rung in RADIUS_LADDER_KM:
            min_lat, max_lat, min_lng, max_lng = bounding_box(lat, lng, rung)
            rows = (
                located.filter(
                    Seller.shop_latitude.between(min_lat, max_lat),
                    Seller.shop_longitude.between(min_lng, max_lng),
                )
                .limit(ShopService.NEARBY_RANK_CAP)
                .all()
            )

            inside = [
                shop
                for shop in rows
                if haversine_km(lat, lng, shop.shop_latitude, shop.shop_longitude)
                <= rung
            ]
            if inside:
                widest = (inside, rung)
                if len(inside) >= per_page:
                    break

        if not widest:
            return None, None

        rows, _searched = widest
        rows.sort(
            key=lambda shop: haversine_km(
                lat, lng, shop.shop_latitude, shop.shop_longitude
            )
        )

        # The rung reported is the tightest one that actually contains every
        # row, not the widest one searched. Two shops at 3 km and 30 km found
        # while widening to 200 km are "within 50 km" -- saying 200 would be
        # true of the search and misleading about the results.
        furthest = haversine_km(
            lat, lng, rows[-1].shop_latitude, rows[-1].shop_longitude
        )
        radius_km = next(
            (rung for rung in RADIUS_LADDER_KM if furthest <= rung),
            RADIUS_LADDER_KM[-1],
        )
        return rows, radius_km

    @staticmethod
    def search_shops(args, user_id=None, market_id=None):
        """Search for shops with filters and pagination"""
        try:
            with session_scope() as session:
                # Build base query
                # joinedload: the loop below reads shop.user and
                # shop.categories on every row, which lazy-loaded one query
                # each per shop.
                query = (
                    session.query(Seller)
                    .join(User)
                    .options(
                        joinedload(Seller.user),
                        joinedload(Seller.categories).joinedload(
                            SellerCategory.category
                        ),
                    )
                )

                # Market browsing (markets feature): server-determined from
                # the URL path, not a client-supplied filter -- see
                # app.markets.services.
                if market_id is not None:
                    query = query.filter(Seller.market_id == market_id)

                # Apply filters
                if args.get("search"):
                    search_term = f"%{args['search']}%"
                    query = query.filter(
                        db.or_(
                            Seller.shop_name.ilike(search_term),
                            Seller.description.ilike(search_term),
                            User.username.ilike(search_term),
                        )
                    )

                if args.get("category"):
                    # `Seller.category` does not exist and never has -- the
                    # link is the seller_categories junction table. Every
                    # request that passed this filter raised AttributeError,
                    # which the broad `except` below turned into a 500 reading
                    # "Failed to search shops". Matched on slug or name so the
                    # chips in the UI can send either.
                    wanted = args["category"]
                    query = query.filter(
                        Seller.categories.any(
                            SellerCategory.category.has(
                                db.or_(
                                    Category.slug == wanted,
                                    Category.name == wanted,
                                )
                            )
                        )
                    )

                if args.get("verified_only"):
                    query = query.filter(
                        Seller.verification_status == SellerVerificationStatus.VERIFIED
                    )

                if args.get("active_only"):
                    query = query.filter(Seller.is_active == True)

                # --- Proximity ---------------------------------------
                # Only when the client actually sent a usable pair.
                # `sort_by=nearby` with a denied location permission falls
                # back to rating rather than erroring: a browse screen that
                # breaks on a permission dialog is worse than one that is
                # merely not sorted the way you asked.
                lat, lng = args.get("latitude"), args.get("longitude")
                near = is_valid_coordinate(lat, lng)
                radius_km = None

                page = args.get("page", 1)
                per_page = min(args.get("per_page", 20), 100)
                offset = (page - 1) * per_page

                sort_by = args.get("sort_by", "rating")
                if sort_by == "nearby" and not near:
                    sort_by = "rating"

                nearby_rows = None
                if near:
                    nearby_rows, radius_km = ShopService._within_ladder(
                        query, lat, lng, per_page
                    )
                    if nearby_rows is None:
                        # Nobody within even the widest rung. The list stops
                        # being distance-restricted and says so, rather than
                        # rendering an empty screen.
                        near = False
                        if sort_by == "nearby":
                            sort_by = "rating"

                # Apply sorting
                if sort_by == "rating":
                    query = query.order_by(Seller.total_rating.desc())
                elif sort_by == "name":
                    query = query.order_by(Seller.shop_name.asc())
                elif sort_by == "recent":
                    query = query.order_by(Seller.created_at.desc())
                elif sort_by == "followers":
                    # This would need a join with follows table
                    query = query.order_by(Seller.created_at.desc())  # Fallback

                if sort_by == "nearby":
                    # Already ranked by true distance across the whole radius
                    # (see _within_ladder) -- slicing here rather than in SQL
                    # is the whole point: ordering a SQL page by distance
                    # afterwards would sort each page correctly and the list
                    # as a whole wrongly.
                    total = len(nearby_rows)
                    # Bound named rather than sliced inline: black formats a
                    # slice with an expression in it as `[offset : offset + n]`
                    # and flake8 then flags E203 on the space it just added.
                    page_end = offset + per_page
                    shops = nearby_rows[offset:page_end]
                else:
                    total = query.count()
                    shops = query.offset(offset).limit(per_page).all()

                # Batched before the loop: _get_shop_stats was 4 queries per
                # shop and _is_followed_by_user 1 more, so a 20-shop page cost
                # ~100 round trips on top of the page query itself.
                stats_by_shop = ShopService._batch_shop_stats(session, shops)
                followed = ShopService._batch_is_followed(
                    session, user_id, [s.user_id for s in shops if s.user_id]
                )

                # Enhance with additional data
                enhanced_shops = []
                for shop in shops:
                    distance_km = None
                    if near and shop.shop_latitude and shop.shop_longitude:
                        distance_km = round(
                            haversine_km(
                                lat, lng, shop.shop_latitude, shop.shop_longitude
                            ),
                            1,
                        )

                    shop_data = {
                        "id": shop.id,
                        "shop_name": shop.shop_name,
                        "shop_slug": shop.shop_slug,
                        "description": shop.description,
                        "banner_url": shop.banner_url,
                        "distance_km": distance_km,
                        "categories": [
                            {
                                "id": sc.category.id,
                                "name": sc.category.name,
                                "slug": sc.category.slug,
                            }
                            for sc in shop.categories
                        ],
                        "verification_status": shop.verification_status.value,
                        "is_active": shop.is_active,
                        "total_rating": shop.total_rating,
                        "total_raters": shop.total_raters,
                        "average_rating": (
                            shop.total_rating / shop.total_raters
                            if shop.total_raters > 0
                            else 0
                        ),
                        "user": {
                            "id": shop.user.id,
                            "username": shop.user.username,
                            "profile_picture": shop.user.profile_picture,
                        },
                        "stats": stats_by_shop.get(
                            shop.id,
                            {
                                "product_count": 0,
                                "post_count": 0,
                                "follower_count": 0,
                            },
                        ),
                    }

                    # Add follow status if user is authenticated
                    if user_id:
                        shop_data["is_followed"] = shop.user_id in followed

                    enhanced_shops.append(shop_data)

                return {
                    "shops": enhanced_shops,
                    "location": {
                        "applied": near,
                        "radius_km": radius_km,
                    },
                    "pagination": {
                        "page": page,
                        "per_page": per_page,
                        "total": total,
                        "pages": (total + per_page - 1) // per_page,
                        "has_next": offset + per_page < total,
                        "has_prev": page > 1,
                    },
                }

        except Exception as e:
            logger.error(f"Shop search failed: {str(e)}")
            raise APIError("Failed to search shops")

    @staticmethod
    def get_shop_details(shop_id, user_id=None):
        """Get detailed shop information"""
        try:
            with session_scope() as session:
                shop = (
                    session.query(Seller)
                    .options(joinedload(Seller.user))
                    .filter(Seller.id == shop_id)
                    .first()
                )

                if not shop:
                    raise NotFoundError("Shop not found")

                # Get shop statistics
                stats = ShopService._get_shop_stats(shop_id)

                # Get recent products
                recent_products = (
                    session.query(Product)
                    .filter(
                        Product.seller_id == shop_id,
                        Product.status == Product.Status.ACTIVE,
                    )
                    .order_by(Product.created_at.desc())
                    .limit(6)
                    .all()
                )

                # Get recent posts
                # Post is now user-level; get posts from the shop owner's user account
                recent_posts = (
                    session.query(Post)
                    .filter(
                        Post.user_id == shop.user_id, Post.status == PostStatus.ACTIVE
                    )
                    .order_by(Post.created_at.desc())
                    .limit(6)
                    .all()
                )

                shop_data = {
                    "id": shop.id,
                    "shop_name": shop.shop_name,
                    # The shop page used to blow the seller's avatar up to
                    # full width for its cover, so every shop showed the same
                    # picture twice.
                    "banner_url": shop.banner_url,
                    "shop_slug": shop.shop_slug,
                    "description": shop.description,
                    # Where the shop is, in words. This endpoint builds its
                    # payload by hand rather than through a schema, so adding
                    # the field to SellerProfileSchema did not reach it.
                    "shop_address": shop_address_line(shop),
                    "shop_latitude": shop.shop_latitude,
                    "shop_longitude": shop.shop_longitude,
                    "categories": [
                        {
                            "id": sc.category.id,
                            "name": sc.category.name,
                            "slug": sc.category.slug,
                        }
                        for sc in shop.categories
                    ],
                    "verification_status": shop.verification_status.value,
                    "is_active": shop.is_active,
                    "total_rating": shop.total_rating,
                    "total_raters": shop.total_raters,
                    "average_rating": (
                        shop.total_rating / shop.total_raters
                        if shop.total_raters > 0
                        else 0
                    ),
                    "policies": shop.policies,
                    "user": {
                        "id": shop.user.id,
                        "username": shop.user.username,
                        "profile_picture": shop.user.profile_picture,
                    },
                    "stats": stats,
                    "recent_products": [
                        {
                            "id": product.id,
                            "name": product.name,
                            "price": float(product.price),
                            "image": ShopService._get_primary_product_image(product),
                        }
                        for product in recent_products
                    ],
                    "recent_posts": [
                        {
                            "id": post.id,
                            "caption": post.caption,
                            "media": ShopService._serialize_post_media(post),
                            "likes_count": len(post.likes),
                            "comments_count": len(post.comments),
                            "created_at": post.created_at.isoformat(),
                        }
                        for post in recent_posts
                    ],
                }

                # Add follow status if user is authenticated
                if user_id:
                    shop_data["is_followed"] = ShopService._is_followed_by_user(
                        shop.user_id, user_id
                    )
                    shop_data["can_follow"] = shop.user_id != user_id

                return shop_data

        except NotFoundError:
            raise
        except Exception as e:
            logger.error(f"Failed to get shop details: {str(e)}")
            raise APIError("Failed to get shop details")

    @staticmethod
    def get_trending_shops(limit=10):
        """Get trending shops based on engagement"""
        try:
            with session_scope() as session:
                # Get shops with high engagement (followers, ratings, recent activity)
                trending_shops = (
                    session.query(Seller)
                    .join(User)
                    .filter(
                        Seller.is_active == True,
                        Seller.verification_status == SellerVerificationStatus.VERIFIED,
                    )
                    .order_by(Seller.total_rating.desc(), Seller.created_at.desc())
                    .limit(limit)
                    .all()
                )

                return [
                    {
                        "id": shop.id,
                        "shop_name": shop.shop_name,
                        "shop_slug": shop.shop_slug,
                        "description": shop.description,
                        "categories": [
                            {
                                "id": sc.category.id,
                                "name": sc.category.name,
                                "slug": sc.category.slug,
                            }
                            for sc in shop.categories
                        ],
                        "total_rating": shop.total_rating,
                        "total_raters": shop.total_raters,
                        "average_rating": (
                            shop.total_rating / shop.total_raters
                            if shop.total_raters > 0
                            else 0
                        ),
                        "user": {
                            "id": shop.user.id,
                            "username": shop.user.username,
                            "profile_picture": shop.user.profile_picture,
                        },
                    }
                    for shop in trending_shops
                ]

        except Exception as e:
            logger.error(f"Failed to get trending shops: {str(e)}")
            return []

    @staticmethod
    def get_shop_categories():
        """Get all shop categories for filtering"""
        try:
            with session_scope() as session:
                categories = (
                    session.query(Category).join(SellerCategory).distinct().all()
                )

                return [
                    {"id": cat.id, "name": cat.name, "slug": cat.slug}
                    for cat in categories
                ]

        except Exception as e:
            logger.error(f"Failed to get shop categories: {str(e)}")
            return []

    @staticmethod
    def _serialize_post_media(post):
        """Serialize social media attachments for a post."""
        if not getattr(post, "social_media", None):
            return []

        media_items = []
        for attachment in post.social_media:
            media = getattr(attachment, "media", None)
            if not media or getattr(media, "is_deleted", False):
                continue

            url_candidates = []
            if hasattr(media, "get_best_variant_for_screen"):
                url_candidates.append(media.get_best_variant_for_screen("desktop"))
                url_candidates.append(media.get_best_variant_for_screen("mobile"))
            if hasattr(media, "get_url"):
                url_candidates.append(media.get_url(MediaVariantType.THUMBNAIL))
                url_candidates.append(media.get_url())
            url_candidates.append(getattr(media, "storage_key", None))

            url = next((u for u in url_candidates if u), None)
            if not url:
                continue

            media_items.append(
                {
                    "url": url,
                    "type": (
                        media.media_type.value
                        if hasattr(media.media_type, "value")
                        else media.media_type
                    ),
                    "alt_text": media.alt_text,
                }
            )

        return media_items

    @staticmethod
    def _get_primary_product_image(product):
        """Safely resolve the primary image URL for a product"""
        if not getattr(product, "images", None):
            return None

        # Prefer featured images before falling back to sort order
        sorted_images = sorted(
            product.images,
            key=lambda img: (
                not getattr(img, "is_featured", False),
                (
                    getattr(img, "sort_order", 0)
                    if getattr(img, "sort_order", None) is not None
                    else 0
                ),
            ),
        )

        for image in sorted_images:
            media = getattr(image, "media", None)
            if not media or getattr(media, "is_deleted", False):
                continue

            # Try responsive variants first, then fall back to original asset
            url_candidates = []
            if hasattr(media, "get_best_variant_for_screen"):
                url_candidates.extend(
                    [
                        media.get_best_variant_for_screen("desktop"),
                        media.get_best_variant_for_screen("mobile"),
                    ]
                )

            if hasattr(media, "get_url"):
                url_candidates.append(media.get_url(MediaVariantType.THUMBNAIL))
                url_candidates.append(media.get_url())

            # Finally, fall back to storage key when URL generation fails
            url_candidates.append(getattr(media, "storage_key", None))

            for url in url_candidates:
                if url:
                    return url

        return None

    @staticmethod
    def _batch_shop_stats(session, sellers):
        """Product/post/follower counts for a page of shops, in 3 queries total.

        _get_shop_stats issues four queries per shop, so a 20-shop directory
        page cost ~80 on its own. These are GROUP BY aggregates keyed by id,
        which is the same information in a fixed number of round trips.
        """
        if not sellers:
            return {}

        seller_ids = [s.id for s in sellers]
        user_ids = [s.user_id for s in sellers if s.user_id]

        product_counts = dict(
            session.query(Product.seller_id, func.count(Product.id))
            .filter(
                Product.seller_id.in_(seller_ids),
                Product.status == Product.Status.ACTIVE,
            )
            .group_by(Product.seller_id)
            .all()
        )

        post_counts = {}
        follower_counts = {}
        if user_ids:
            post_counts = dict(
                session.query(Post.user_id, func.count(Post.id))
                .filter(Post.user_id.in_(user_ids), Post.status == PostStatus.ACTIVE)
                .group_by(Post.user_id)
                .all()
            )
            follower_counts = dict(
                session.query(Follow.followee_id, func.count(Follow.follower_id))
                .filter(Follow.followee_id.in_(user_ids))
                .group_by(Follow.followee_id)
                .all()
            )

        return {
            seller.id: {
                "product_count": product_counts.get(seller.id, 0),
                "post_count": post_counts.get(seller.user_id, 0),
                "follower_count": follower_counts.get(seller.user_id, 0),
            }
            for seller in sellers
        }

    @staticmethod
    def _batch_is_followed(session, user_id, shop_user_ids):
        """Which of these shop owners the viewer follows -- one query, not one
        per shop."""
        if not user_id or not shop_user_ids:
            return set()
        rows = (
            session.query(Follow.followee_id)
            .filter(
                Follow.follower_id == user_id,
                Follow.followee_id.in_(list(shop_user_ids)),
            )
            .all()
        )
        return {r[0] for r in rows}

    @staticmethod
    def _get_shop_stats(shop_id):
        """Get shop statistics"""
        try:
            with session_scope() as session:
                # Get product count
                product_count = (
                    session.query(Product)
                    .filter(
                        Product.seller_id == shop_id,
                        Product.status == Product.Status.ACTIVE,
                    )
                    .count()
                )

                # Get post count
                shop_user = session.query(Seller).filter(Seller.id == shop_id).first()
                if not shop_user:
                    return {
                        "product_count": 0,
                        "post_count": 0,
                        "follower_count": 0,
                    }

                post_count = (
                    session.query(Post)
                    .filter(
                        Post.user_id == shop_user.user_id,
                        Post.status == PostStatus.ACTIVE,
                    )
                    .count()
                )

                # Get follower count - fix type mismatch
                # shop_id is integer, but followee_id is string (user_id)

                follower_count = (
                    session.query(Follow)
                    .filter(
                        Follow.followee_id == shop_user.user_id,
                        # Follow.is_active == True
                    )
                    .count()
                )

                return {
                    "product_count": product_count,
                    "post_count": post_count,
                    "follower_count": follower_count,
                }

        except Exception as e:
            logger.error(f"Failed to get shop stats: {str(e)}")
            return {
                "product_count": 0,
                "post_count": 0,
                "follower_count": 0,
            }

    @staticmethod
    def _is_followed_by_user(shop_user_id, user_id):
        """Check if user follows this shop"""
        try:
            with session_scope() as session:
                follow = (
                    session.query(Follow)
                    .filter(
                        Follow.follower_id == user_id,
                        Follow.followee_id == shop_user_id,
                        # Follow.is_active == True
                    )
                    .first()
                )
                return follow is not None

        except Exception as e:
            logger.error(f"Failed to check follow status: {str(e)}")
            return False


class SellerStartCardsService:
    """Service for managing seller onboarding/start cards"""

    @staticmethod
    def get_seller_start_cards(seller_id: int) -> Dict[str, Any]:
        """
        Get actionable start cards for seller onboarding with completion status.

        Returns cards with title, description, CTA, and completion state.
        Efficient for dashboard load with single DB session.
        """
        try:
            with session_scope() as session:
                # Get seller and user data in one query
                seller = (
                    session.query(Seller)
                    .options(joinedload(Seller.user))
                    .filter(Seller.id == seller_id)
                    .first()
                )

                if not seller:
                    raise NotFoundError("Seller not found")

                user = seller.user

                # Batch all completion checks in one session
                cards_data = SellerStartCardsService._compute_card_completion(
                    session, seller, user
                )

                return {
                    "items": cards_data,
                    "metadata": {
                        "seller_id": seller_id,
                        "generated_at": datetime.utcnow().isoformat(),
                    },
                }

        except Exception as e:
            logger.error(f"Failed to get seller start cards: {str(e)}")
            raise APIError("Failed to get seller start cards", 500)

    @staticmethod
    def _compute_card_completion(
        session, seller: Seller, user: User
    ) -> List[Dict[str, Any]]:
        """Compute completion status for all start cards"""

        # Card 1: Profile Setup
        profile_setup_completed = bool(
            seller.shop_name and seller.description and user.profile_picture
        )

        # Card 2: Add First Product
        product_count = (
            session.query(Product)
            .filter(
                Product.seller_id == seller.id, Product.status == Product.Status.ACTIVE
            )
            .count()
        )
        add_first_product_completed = product_count > 0

        # Card 3: Verify Email
        verify_email_completed = user.email_verified

        # Card 4: Fulfill Pending Orders
        pending_orders_count = (
            session.query(OrderItem)
            .filter(
                OrderItem.seller_id == seller.id,
                OrderItem.status == OrderItem.Status.PENDING,
            )
            .count()
        )
        fulfill_pending_orders_completed = pending_orders_count == 0

        # Card 5: Publish First Post
        post_count = (
            session.query(Post)
            .filter(Post.user_id == user.id, Post.status == PostStatus.ACTIVE)
            .count()
        )
        publish_first_post_completed = post_count > 0

        return [
            {
                "key": "profile_setup",
                "title": "Complete Your Profile",
                "description": "Add your shop name, description, and profile picture to build trust with customers.",
                "cta": {"label": "Complete Profile", "href": PROFILE_SETUP_HREF},
                "completed": profile_setup_completed,
                "progress": {
                    "current": sum(
                        [
                            bool(seller.shop_name),
                            bool(seller.description),
                            bool(user.profile_picture),
                        ]
                    ),
                    "target": 3,
                },
            },
            {
                "key": "add_first_product",
                "title": "Add Your First Product",
                "description": "Start selling by adding your first product to your shop.",
                "cta": {"label": "Add Product", "href": ADD_FIRST_PRODUCT_HREF},
                "completed": add_first_product_completed,
                "progress": {"current": product_count, "target": 1},
            },
            {
                "key": "verify_email",
                "title": "Verify Your Email",
                "description": "Verify your email address to secure your account and receive important updates.",
                "cta": {"label": "Verify Email", "href": VERIFY_EMAIL_HREF},
                "completed": verify_email_completed,
            },
            {
                "key": "fulfill_pending_orders",
                "title": "Fulfill Pending Orders",
                "description": f"You have {pending_orders_count} pending orders waiting to be processed.",
                "cta": {"label": "View Orders", "href": VIEW_ORDERS_HREF},
                "completed": fulfill_pending_orders_completed,
                "progress": {"current": pending_orders_count, "target": 0},
            },
            {
                "key": "publish_first_post",
                "title": "Engage Your Audience",
                "description": "Publish your first social post to connect with customers and showcase your products.",
                "cta": {"label": "Create Post", "href": CREATE_POST_HREF},
                "completed": publish_first_post_completed,
                "progress": {"current": post_count, "target": 1},
            },
        ]


class SellerAnalyticsService:
    """Service for seller analytics and graph data"""

    @staticmethod
    def get_seller_analytics_overview(
        seller_id: int, window_days: int = 30
    ) -> Dict[str, Any]:
        """
        Get quick overview metrics for seller dashboard header.

        Returns revenue, orders, views, and conversion rate for the specified window.
        """
        try:
            cache_key = f"seller:{seller_id}:analytics:overview:{window_days}"

            # Try cache first
            cached_data = redis_client.get(cache_key)
            if cached_data:
                import json

                return json.loads(cached_data)

            with session_scope() as session:
                end_date = datetime.utcnow()
                start_date = end_date - timedelta(days=window_days)

                # Get seller's product IDs for view calculations
                product_ids = [
                    p.id
                    for p in session.query(Product.id)
                    .filter(Product.seller_id == seller_id)
                    .all()
                ]

                if not product_ids:
                    # New seller with no products
                    overview = {
                        "revenue_30d": 0.0,
                        "orders_30d": 0,
                        "views_30d": 0,
                        "conversion_30d": 0.0,
                    }
                else:
                    # Revenue and orders from OrderItem
                    revenue_result = (
                        session.query(func.sum(OrderItem.price * OrderItem.quantity))
                        .filter(
                            OrderItem.seller_id == seller_id,
                            OrderItem.created_at >= start_date,
                            OrderItem.created_at <= end_date,
                        )
                        .scalar()
                    )

                    orders_result = (
                        session.query(func.count(OrderItem.id))
                        .filter(
                            OrderItem.seller_id == seller_id,
                            OrderItem.created_at >= start_date,
                            OrderItem.created_at <= end_date,
                        )
                        .scalar()
                    )

                    # Views from ProductView
                    views_result = (
                        session.query(func.count(ProductView.id))
                        .filter(
                            ProductView.product_id.in_(product_ids),
                            ProductView.viewed_at >= start_date,
                            ProductView.viewed_at <= end_date,
                        )
                        .scalar()
                    )

                    # Calculate conversion rate
                    conversion_rate = 0.0
                    if views_result and views_result > 0:
                        conversion_rate = round(
                            (orders_result or 0) / views_result * 100, 2
                        )

                    overview = {
                        "revenue_30d": float(revenue_result or 0),
                        "orders_30d": orders_result or 0,
                        "views_30d": views_result or 0,
                        "conversion_30d": conversion_rate,
                    }

                # Cache for 5 minutes
                import json

                redis_client.setex(cache_key, 300, json.dumps(overview))

                return overview

        except Exception as e:
            logger.error(f"Failed to get seller analytics overview: {str(e)}")
            raise APIError("Failed to get seller analytics overview", 500)

    @staticmethod
    def get_seller_analytics_timeseries(
        seller_id: int,
        metric: str,
        bucket: str,
        start_date: datetime,
        end_date: datetime,
    ) -> Dict[str, Any]:
        """
        Get time-bucketed analytics data for seller graphs.

        Args:
            seller_id: Seller ID
            metric: 'sales', 'orders', 'views', 'conversion'
            bucket: 'day', 'week', 'month'
            start_date: Start date for the series
            end_date: End date for the series
        """
        try:
            # Validate inputs
            valid_metrics = ["sales", "orders", "views", "conversion"]
            valid_buckets = ["day", "week", "month"]

            if metric not in valid_metrics:
                raise ValidationError(
                    f"Invalid metric. Must be one of: {valid_metrics}"
                )
            if bucket not in valid_buckets:
                raise ValidationError(
                    f"Invalid bucket. Must be one of: {valid_buckets}"
                )

            cache_key = f"seller:{seller_id}:analytics:{metric}:{bucket}:{start_date.date()}:{end_date.date()}"

            # Try cache first
            cached_data = redis_client.get(cache_key)
            if cached_data:
                import json

                return json.loads(cached_data)

            with session_scope() as session:
                # Get seller's product IDs for view calculations
                product_ids = [
                    p.id
                    for p in session.query(Product.id)
                    .filter(Product.seller_id == seller_id)
                    .all()
                ]

                if not product_ids and metric in ["views", "conversion"]:
                    # Return empty series for new sellers
                    result = {
                        "metric": metric,
                        "bucket": bucket,
                        "series": [],
                        "totals": {"value": 0, "count": 0},
                    }
                else:
                    series_data = SellerAnalyticsService._build_timeseries_data(
                        session,
                        seller_id,
                        product_ids,
                        metric,
                        bucket,
                        start_date,
                        end_date,
                    )

                    result = {
                        "metric": metric,
                        "bucket": bucket,
                        "series": series_data["series"],
                        "totals": series_data["totals"],
                    }

                # Cache for 5 minutes
                import json

                redis_client.setex(cache_key, 300, json.dumps(result))

                return result

        except Exception as e:
            logger.error(f"Failed to get seller analytics timeseries: {str(e)}")
            raise APIError("Failed to get seller analytics timeseries", 500)

    @staticmethod
    def _build_timeseries_data(
        session,
        seller_id: int,
        product_ids: List[str],
        metric: str,
        bucket: str,
        start_date: datetime,
        end_date: datetime,
    ) -> Dict[str, Any]:
        """Build time-bucketed data for the specified metric"""

        # Map bucket to SQL date truncation
        bucket_map = {"day": "day", "week": "week", "month": "month"}

        if metric == "sales":
            # Revenue over time
            query = (
                session.query(
                    func.date_trunc(bucket_map[bucket], OrderItem.created_at).label(
                        "bucket_start"
                    ),
                    func.sum(OrderItem.price * OrderItem.quantity).label("value"),
                )
                .filter(
                    OrderItem.seller_id == seller_id,
                    OrderItem.created_at >= start_date,
                    OrderItem.created_at <= end_date,
                )
                .group_by(func.date_trunc(bucket_map[bucket], OrderItem.created_at))
                .order_by("bucket_start")
            )

        elif metric == "orders":
            # Order count over time
            query = (
                session.query(
                    func.date_trunc(bucket_map[bucket], OrderItem.created_at).label(
                        "bucket_start"
                    ),
                    func.count(OrderItem.id).label("value"),
                )
                .filter(
                    OrderItem.seller_id == seller_id,
                    OrderItem.created_at >= start_date,
                    OrderItem.created_at <= end_date,
                )
                .group_by(func.date_trunc(bucket_map[bucket], OrderItem.created_at))
                .order_by("bucket_start")
            )

        elif metric == "views":
            # Product views over time
            query = (
                session.query(
                    func.date_trunc(bucket_map[bucket], ProductView.viewed_at).label(
                        "bucket_start"
                    ),
                    func.count(ProductView.id).label("value"),
                )
                .filter(
                    ProductView.product_id.in_(product_ids),
                    ProductView.viewed_at >= start_date,
                    ProductView.viewed_at <= end_date,
                )
                .group_by(func.date_trunc(bucket_map[bucket], ProductView.viewed_at))
                .order_by("bucket_start")
            )

        elif metric == "conversion":
            # Conversion rate over time (orders/views)
            # This is more complex - we need to join views and orders by time bucket
            views_query = (
                session.query(
                    func.date_trunc(bucket_map[bucket], ProductView.viewed_at).label(
                        "bucket_start"
                    ),
                    func.count(ProductView.id).label("views"),
                )
                .filter(
                    ProductView.product_id.in_(product_ids),
                    ProductView.viewed_at >= start_date,
                    ProductView.viewed_at <= end_date,
                )
                .group_by(func.date_trunc(bucket_map[bucket], ProductView.viewed_at))
                .subquery()
            )

            orders_query = (
                session.query(
                    func.date_trunc(bucket_map[bucket], OrderItem.created_at).label(
                        "bucket_start"
                    ),
                    func.count(OrderItem.id).label("orders"),
                )
                .filter(
                    OrderItem.seller_id == seller_id,
                    OrderItem.created_at >= start_date,
                    OrderItem.created_at <= end_date,
                )
                .group_by(func.date_trunc(bucket_map[bucket], OrderItem.created_at))
                .subquery()
            )

            # Join views and orders, calculate conversion rate
            query = (
                session.query(
                    func.coalesce(
                        views_query.c.bucket_start, orders_query.c.bucket_start
                    ).label("bucket_start"),
                    func.coalesce(views_query.c.views, 0).label("views"),
                    func.coalesce(orders_query.c.orders, 0).label("orders"),
                    func.case(
                        (
                            func.coalesce(views_query.c.views, 0) > 0,
                            func.round(
                                func.coalesce(orders_query.c.orders, 0)
                                * 100.0
                                / func.coalesce(views_query.c.views, 0),
                                2,
                            ),
                        ),
                        else_=0,
                    ).label("value"),
                )
                .outerjoin(
                    orders_query,
                    views_query.c.bucket_start == orders_query.c.bucket_start,
                )
                .outerjoin(
                    views_query,
                    orders_query.c.bucket_start == views_query.c.bucket_start,
                )
                .order_by("bucket_start")
            )

        # Execute query and format results
        results = query.all()

        series = []
        total_value = 0
        total_count = 0

        for row in results:
            bucket_start = row.bucket_start.isoformat() if row.bucket_start else None
            value = float(row.value) if row.value is not None else 0.0

            series.append({"bucket_start": bucket_start, "value": value})

            total_value += value
            total_count += 1

        return {
            "series": series,
            "totals": {"value": total_value, "count": total_count},
        }
