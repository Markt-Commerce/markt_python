"""``flask create-admin``: provision a staff account from the server.

Staff standing has no self-serve path (see ``User.is_admin``); a super_admin
grants it from the console. That leaves the first super_admin on a fresh
database with nobody to grant it, which is the gap this closes -- run it once
on the box after ``flask db upgrade`` and sign in at the admin console.

The account is created email-verified with no buyer or seller profile: staff
sign in through ``AdminAuthService.login``, which needs neither.

An existing address is never taken over silently. ``--promote`` grants the role
to that account and leaves its password alone; without it the command refuses.

The actual work lives in :mod:`app.admin.provisioning`, shared with the
environment/CI bootstrap seed (``flask seed-admin``) and the invite flow.
"""

import click
from flask.cli import with_appcontext

from app.admin.permissions import AdminRole
from app.admin.provisioning import (
    AdminProvisionError,
    ensure_bootstrap_admin,
    provision_admin,
)
from app.libs.session import session_scope
from app.users.models import User

ROLE_CHOICES = [role.value for role in AdminRole]


@click.command("create-admin")
@click.option("--email", prompt=True, help="Sign-in address for the account.")
@click.option(
    "--role",
    type=click.Choice(ROLE_CHOICES),
    default=AdminRole.SUPER_ADMIN.value,
    show_default=True,
    help="Staff role to grant.",
)
@click.option("--username", default=None, help="Defaults to one derived from email.")
@click.option(
    "--promote",
    is_flag=True,
    help="Grant the role to an existing account instead of refusing.",
)
@click.option(
    "--password",
    envvar="MARKT_ADMIN_PASSWORD",
    default=None,
    help="Prompted for (hidden) when omitted; or set MARKT_ADMIN_PASSWORD.",
)
@with_appcontext
def create_admin(email, role, username, promote, password):
    """Create a staff account for the admin console, or promote one."""
    with session_scope() as session:
        exists = session.query(User.id).filter(User.email == email.strip().lower())
        if not password and not (promote and exists.first()):
            password = click.prompt(
                "Password", hide_input=True, confirmation_prompt=True
            )
        try:
            user, created = provision_admin(
                session,
                email=email,
                role=role,
                password=password,
                username=username,
                promote=promote,
            )
        except AdminProvisionError as e:
            raise click.ClickException(str(e)) from e
        user_id, user_email, user_name = user.id, user.email, user.username

    verb = "Created" if created else "Promoted"
    click.echo(f"{verb} {role} {user_email} (id {user_id}, username {user_name}).")


@click.command("seed-admin")
@with_appcontext
def seed_admin():
    """Seed the first super_admin from BOOTSTRAP_SUPERADMIN_* env vars.

    The non-interactive counterpart to ``create-admin``, for CI/deploy: it
    reads the address and password from the environment (e.g. GitHub secrets)
    and creates a super_admin only if none exists yet. Safe to run on every
    deploy -- it does nothing once an admin is present.
    """
    email = ensure_bootstrap_admin()
    if email:
        click.echo(f"Seeded super_admin (id {email}).")
    else:
        click.echo(
            "No seed performed (an admin already exists, or "
            "BOOTSTRAP_SUPERADMIN_EMAIL/PASSWORD is unset)."
        )
