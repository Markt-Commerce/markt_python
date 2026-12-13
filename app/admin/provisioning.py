"""Provisioning of staff accounts, shared by every entry point that makes one.

Historically this logic lived inside the ``flask create-admin`` CLI command.
It now lives here so the CLI, the environment/CI bootstrap seed
(:func:`ensure_bootstrap_admin`) and the invite-accept flow
(:mod:`app.admin.invites`) all create staff accounts the same way -- same
password policy, same audit trail, same "promote an existing account instead
of taking its address over" rule.

Staff standing still has no self-serve path (see ``User.is_admin`` and
``app/admin/permissions.py``): these are the only ways an account becomes
staff, and each one is deliberate and recorded.
"""

import logging

from marshmallow import ValidationError as SchemaValidationError

from app.admin.permissions import AdminRole
from app.admin.services import AdminAuditService
from app.libs.session import session_scope
from app.users.models import User
from app.users.schemas import UserRegisterSchema
from app.users.services import unique_username

logger = logging.getLogger(__name__)

# The audit log requires an actor. A shell on the server, or the app booting,
# has no signed-in staff member to name, so the account itself stands in and
# the reason tells a reader the grant came from the box, not the console.
CLI_REASON = "flask create-admin (server CLI)"
BOOTSTRAP_REASON = "bootstrap seed (BOOTSTRAP_SUPERADMIN_* environment)"


class AdminProvisionError(Exception):
    """A refusal the operator can act on, shown without a traceback."""


def validate_password(password: str) -> None:
    """The customer signup rules, so staff passwords are no weaker."""
    try:
        UserRegisterSchema().fields["password"].deserialize(password)
    except SchemaValidationError as e:
        raise AdminProvisionError(" ".join(e.messages)) from e


def provision_admin(
    session,
    email: str,
    role: str,
    password: str = None,
    username: str = None,
    promote: bool = False,
    reason: str = CLI_REASON,
):
    """Create a staff account, or grant ``role`` to an existing one.

    Returns ``(user, created)``. Writes on the caller's session together with
    an audit row, so the account and its record of creation commit as one.
    """
    email = email.strip().lower()
    AdminRole(role)  # unknown roles fail here rather than granting nothing

    user = session.query(User).filter(User.email == email).first()
    if user:
        if user.deleted_at:
            raise AdminProvisionError(f"{email} belongs to a deleted account.")
        if not promote:
            raise AdminProvisionError(
                f"{email} already has an account. Re-run with --promote to "
                f"grant it the {role} role (its password is left unchanged)."
            )
        before = {"admin_role": user.admin_role}
        user.admin_role = role
        AdminAuditService.record(
            session,
            user,
            "user.role_change",
            target_type="user",
            target_id=user.id,
            reason=f"{reason} --promote",
            before=before,
            after={"admin_role": role},
        )
        return user, False

    if not password:
        raise AdminProvisionError("A password is required for a new account.")
    validate_password(password)

    username = (username or "").strip()
    if username:
        if session.query(User).filter(User.username == username).first():
            raise AdminProvisionError(f"Username {username!r} is already taken.")
    else:
        username = unique_username(session, email)

    user = User(
        email=email,
        username=username,
        is_buyer=False,
        is_seller=False,
        is_active=True,
        # Created by an operator, not through a signup the address owner could
        # have mistyped.
        email_verified=True,
        admin_role=role,
    )
    user.set_password(password)
    session.add(user)
    session.flush()

    AdminAuditService.record(
        session,
        user,
        "user.create_admin",
        target_type="user",
        target_id=user.id,
        reason=reason,
        after={"email": email, "admin_role": role},
    )
    return user, True


def _an_admin_exists(session) -> bool:
    """True if any staff account exists (legacy ``is_admin`` or any role)."""
    return (
        session.query(User.id)
        .filter((User.is_admin.is_(True)) | (User.admin_role.isnot(None)))
        .first()
        is not None
    )


def ensure_bootstrap_admin():
    """Seed the first super_admin from the environment, if configured.

    No-op unless both ``BOOTSTRAP_SUPERADMIN_EMAIL`` and ``_PASSWORD`` are set,
    and a no-op the moment any admin already exists -- so it is safe to run on
    every startup and from CI. If the bootstrap email already belongs to a
    plain account it is promoted rather than refused.

    Never raises: a fresh deploy whose tables are not migrated yet, or a
    password that fails the policy, is logged and skipped, not fatal to boot.
    Returns the super_admin's id when it created/promoted one, else ``None``.
    """
    from main.config import settings

    email = (settings.BOOTSTRAP_SUPERADMIN_EMAIL or "").strip().lower()
    password = settings.BOOTSTRAP_SUPERADMIN_PASSWORD or ""
    if not email or not password:
        return None
    username = (settings.BOOTSTRAP_SUPERADMIN_USERNAME or "").strip() or None

    try:
        with session_scope() as session:
            if _an_admin_exists(session):
                logger.info("bootstrap admin: an admin already exists; skipping")
                return None
            user, created = provision_admin(
                session,
                email=email,
                role=AdminRole.SUPER_ADMIN.value,
                password=password,
                username=username,
                promote=True,
                reason=BOOTSTRAP_REASON,
            )
            user_id = user.id
        logger.warning(
            "bootstrap admin: %s super_admin %s from environment",
            "created" if created else "promoted",
            email,
        )
        return user_id
    except AdminProvisionError as e:
        logger.error("bootstrap admin: refused to seed %s: %s", email, e)
        return None
    except Exception:
        logger.exception("bootstrap admin: could not seed super admin")
        return None
