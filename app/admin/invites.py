"""Admin invites: the console path to creating staff, the alternative to the
server CLI.

A super_admin creates an invite for an email + role; the invitee receives a
link carrying a single-use token and, on accepting it, either sets their own
password (a brand-new account) or simply has the role granted (an account they
already have). The invitee -- not the super_admin -- chooses the password, so
no one ever knows another staff member's credentials.

Only the SHA-256 hash of the token is stored (see AdminInvite), so this table
is useless to an attacker. Invites expire, can be revoked, and every step is
written to the admin audit log.
"""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta
from math import ceil

from app.libs import email_layout as L
from app.libs.email_service import email_service
from app.libs.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)
from app.libs.session import read_scope, session_scope
from app.users.models import User
from main.config import settings

from .models import AdminInvite
from .permissions import AdminRole, is_super_admin
from .provisioning import AdminProvisionError, provision_admin, validate_password
from .services import AdminAuditService

logger = logging.getLogger(__name__)

VALID_ROLES = {role.value for role in AdminRole}


def _hash(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _role_label(role: str) -> str:
    return role.replace("_", " ").title()


def _accept_url(raw_token: str) -> str:
    return f"{settings.ADMIN_CONSOLE_BASE_URL}/accept-invite?token={raw_token}"


def _display_status(invite: AdminInvite) -> str:
    if invite.status == "pending" and invite.expires_at < datetime.utcnow():
        return "expired"
    return invite.status


def _serialize(invite: AdminInvite, *, accept_url: str = None) -> dict:
    data = {
        "id": invite.id,
        "email": invite.email,
        "admin_role": invite.admin_role,
        "status": _display_status(invite),
        "invited_by_id": invite.invited_by_id,
        "invited_by_email": (invite.invited_by.email if invite.invited_by else None),
        "accepted_user_id": invite.accepted_user_id,
        "expires_at": invite.expires_at.isoformat() if invite.expires_at else None,
        "accepted_at": invite.accepted_at.isoformat() if invite.accepted_at else None,
        "created_at": invite.created_at.isoformat() if invite.created_at else None,
    }
    if accept_url is not None:
        data["accept_url"] = accept_url
    return data


class AdminInviteService:
    @staticmethod
    def _load(session, invite_id) -> AdminInvite:
        invite = session.query(AdminInvite).get(invite_id)
        if not invite:
            raise NotFoundError("Invite not found")
        return invite

    @staticmethod
    def create(actor, email: str, admin_role: str) -> dict:
        """Create (or replace) a pending invite and email the link."""
        if not is_super_admin(actor):
            raise ForbiddenError("Only a super admin may invite staff")
        email = (email or "").strip().lower()
        if not email or "@" not in email:
            raise ValidationError("A valid email is required")
        if admin_role not in VALID_ROLES:
            raise ValidationError("Unknown admin role")

        raw_token = secrets.token_urlsafe(32)
        ttl = timedelta(hours=settings.ADMIN_INVITE_TTL_HOURS)

        with session_scope() as session:
            # A deleted account can't be made staff; say so now rather than at
            # accept time.
            existing_user = session.query(User).filter(User.email == email).first()
            if existing_user and existing_user.deleted_at:
                raise ValidationError("That email belongs to a deleted account")
            if existing_user and is_super_admin(existing_user):
                raise ConflictError("That account is already a super admin")

            # Supersede any live pending invite for this email, so there is at
            # most one usable link out at a time.
            now = datetime.utcnow()
            for old in (
                session.query(AdminInvite)
                .filter(
                    AdminInvite.email == email,
                    AdminInvite.status == "pending",
                )
                .all()
            ):
                old.status = "revoked"

            invite = AdminInvite(
                email=email,
                admin_role=admin_role,
                token_hash=_hash(raw_token),
                status="pending",
                invited_by_id=getattr(actor, "id", None),
                expires_at=now + ttl,
            )
            session.add(invite)
            session.flush()

            AdminAuditService.record(
                session,
                actor,
                "admin.invite_create",
                target_type="admin_invite",
                target_id=invite.id,
                after={"email": email, "admin_role": admin_role},
            )
            payload = _serialize(invite, accept_url=_accept_url(raw_token))

        # Email outside the transaction: a slow mail API must not hold a DB
        # transaction open, and a failed send must not roll back the invite.
        payload["email_sent"] = _send_invite_email_safely(
            invite_payload=payload, raw_token=raw_token
        )
        return payload

    @staticmethod
    def list_invites(status=None, page=1, per_page=20) -> dict:
        page = max(1, int(page or 1))
        per_page = min(100, max(1, int(per_page or 20)))
        now = datetime.utcnow()

        with read_scope() as session:
            query = session.query(AdminInvite)
            if status == "pending":
                query = query.filter(
                    AdminInvite.status == "pending", AdminInvite.expires_at >= now
                )
            elif status == "expired":
                query = query.filter(
                    AdminInvite.status == "pending", AdminInvite.expires_at < now
                )
            elif status in ("accepted", "revoked"):
                query = query.filter(AdminInvite.status == status)

            total = query.order_by(None).count()
            rows = (
                query.order_by(AdminInvite.created_at.desc())
                .limit(per_page)
                .offset((page - 1) * per_page)
                .all()
            )
            items = [_serialize(i) for i in rows]

        return {
            "items": items,
            "page": page,
            "per_page": per_page,
            "total_items": total,
            "total_pages": ceil(total / per_page) if total else 0,
        }

    @staticmethod
    def revoke(actor, invite_id) -> dict:
        if not is_super_admin(actor):
            raise ForbiddenError("Only a super admin may revoke invites")
        with session_scope() as session:
            invite = AdminInviteService._load(session, invite_id)
            if invite.status != "pending":
                raise ValidationError(
                    f"This invite is already {_display_status(invite)}"
                )
            invite.status = "revoked"
            AdminAuditService.record(
                session,
                actor,
                "admin.invite_revoke",
                target_type="admin_invite",
                target_id=invite.id,
                before={"status": "pending"},
                after={"status": "revoked"},
            )
            return _serialize(invite)

    @staticmethod
    def resend(actor, invite_id) -> dict:
        """Rotate the token on a live invite and email the new link."""
        if not is_super_admin(actor):
            raise ForbiddenError("Only a super admin may resend invites")
        raw_token = secrets.token_urlsafe(32)
        with session_scope() as session:
            invite = AdminInviteService._load(session, invite_id)
            if _display_status(invite) != "pending":
                raise ValidationError(
                    f"This invite is {_display_status(invite)}; create a new one"
                )
            # Rotate so an older link that may have leaked stops working.
            invite.token_hash = _hash(raw_token)
            invite.expires_at = datetime.utcnow() + timedelta(
                hours=settings.ADMIN_INVITE_TTL_HOURS
            )
            AdminAuditService.record(
                session,
                actor,
                "admin.invite_resend",
                target_type="admin_invite",
                target_id=invite.id,
            )
            payload = _serialize(invite, accept_url=_accept_url(raw_token))
        payload["email_sent"] = _send_invite_email_safely(
            invite_payload=payload, raw_token=raw_token
        )
        return payload

    @staticmethod
    def preview(raw_token: str) -> dict:
        """Public: what a token is good for, so the accept page can render.

        Tells the holder whether a password is needed (a brand-new account) or
        not (the email already has a Markt account). Only the invitee holds the
        token, so this does not leak account existence to anyone else.
        """
        token_hash = _hash((raw_token or "").strip())
        with read_scope() as session:
            invite = (
                session.query(AdminInvite)
                .filter(AdminInvite.token_hash == token_hash)
                .first()
            )
            if not invite or _display_status(invite) != "pending":
                raise NotFoundError("This invite link is invalid or has expired")
            user = session.query(User).filter(User.email == invite.email).first()
            needs_password = user is None
            return {
                "email": invite.email,
                "admin_role": invite.admin_role,
                "expires_at": invite.expires_at.isoformat(),
                "needs_password": needs_password,
            }

    @staticmethod
    def accept(raw_token: str, password: str = None, username: str = None) -> dict:
        """Public: the invitee claims the invite, becoming staff."""
        token_hash = _hash((raw_token or "").strip())
        with session_scope() as session:
            invite = (
                session.query(AdminInvite)
                .filter(AdminInvite.token_hash == token_hash)
                .first()
            )
            if not invite or _display_status(invite) != "pending":
                raise ValidationError("This invite link is invalid or has expired")

            existing = session.query(User).filter(User.email == invite.email).first()
            if existing and existing.banned_at:
                raise ValidationError(
                    "This account is banned; it can't accept a staff invite"
                )
            if password:
                validate_password(password)  # clean error before any writes

            try:
                user, created = provision_admin(
                    session,
                    email=invite.email,
                    role=invite.admin_role,
                    password=password,
                    username=username,
                    promote=True,
                    reason=f"admin invite #{invite.id} accepted",
                )
            except AdminProvisionError as e:
                raise ValidationError(str(e)) from e

            invite.status = "accepted"
            invite.accepted_at = datetime.utcnow()
            invite.accepted_user_id = user.id
            AdminAuditService.record(
                session,
                user,
                "admin.invite_accept",
                target_type="admin_invite",
                target_id=invite.id,
                after={"email": invite.email, "admin_role": invite.admin_role},
            )
            return {
                "email": user.email,
                "admin_role": invite.admin_role,
                "created": created,
                "user_id": user.id,
            }


def _send_invite_email_safely(*, invite_payload: dict, raw_token: str) -> bool:
    """Compose + send from a serialized payload (no live ORM object needed)."""
    try:
        role = _role_label(invite_payload["admin_role"])
        url = _accept_url(raw_token)
        body = (
            L.header("Admin invite", "You've been invited to Markt staff")
            + L.note(
                f"You've been invited to the Markt admin console as a "
                f"{role}. Use the button below to set up your account."
            )
            + L.button("Accept invite", url)
            + L.note(
                "If you weren't expecting this you can ignore this email and "
                "nothing happens."
            )
        )
        html = L.shell(
            "Your Markt admin invite",
            f"Set up your Markt {role} account.",
            body,
            footer_note="You're receiving this because a Markt administrator invited you.",
        )
        text = (
            f"You've been invited to the Markt admin console as {role}.\n\n"
            f"Set up your account: {url}"
        )
        return email_service.send_email(
            to_email=invite_payload["email"],
            subject="You're invited to the Markt admin console",
            html_content=html,
            text_content=text,
            from_email=settings.RESEND_TRANSACTIONAL_FROM_EMAIL,
            from_name=settings.RESEND_TRANSACTIONAL_FROM_NAME,
            reply_to=settings.EMAIL_REPLY_TO or None,
        )
    except Exception:
        logger.exception("admin invite: failed to send invite email")
        return False
