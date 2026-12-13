"""Bootstrap seed and shared provisioning (app/admin/provisioning.py).

Service-level tests with mocked session scopes, mirroring tests/test_admin_users.py.
Run in the Docker/CI env -- these import the full ORM stack.
"""

from unittest.mock import MagicMock, patch

from main.config import settings

from app.admin.provisioning import ensure_bootstrap_admin, provision_admin
from app.users.models import User

VALID_PASSWORD = "Sup3rSecret"  # 8+, upper, lower, digit


def _session(first=None):
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = first
    return session


def _added_users(session):
    return [
        c.args[0] for c in session.add.call_args_list if isinstance(c.args[0], User)
    ]


# --- provision_admin ------------------------------------------------------


@patch("app.admin.provisioning.session_scope")
def test_provision_creates_super_admin(mock_scope):
    session = _session(first=None)  # no existing user / no username clash
    user, created = provision_admin(
        session, email="Boss@Markt.co", role="super_admin", password=VALID_PASSWORD
    )
    assert created is True
    assert user.email == "boss@markt.co"
    assert user.admin_role == "super_admin"
    assert user.email_verified is True and user.is_buyer is False


@patch("app.admin.provisioning.session_scope")
def test_provision_refuses_weak_password(mock_scope):
    from app.admin.provisioning import AdminProvisionError

    session = _session(first=None)
    try:
        provision_admin(session, email="a@b.co", role="support", password="weak")
        assert False, "expected AdminProvisionError"
    except AdminProvisionError:
        pass


# --- ensure_bootstrap_admin ----------------------------------------------


@patch("app.admin.provisioning.session_scope")
def test_bootstrap_noop_when_unset(mock_scope, monkeypatch):
    monkeypatch.setattr(settings, "BOOTSTRAP_SUPERADMIN_EMAIL", "")
    monkeypatch.setattr(settings, "BOOTSTRAP_SUPERADMIN_PASSWORD", "")
    assert ensure_bootstrap_admin() is None
    mock_scope.assert_not_called()  # never touches the DB


@patch("app.admin.provisioning.session_scope")
def test_bootstrap_seeds_when_no_admin(mock_scope, monkeypatch):
    monkeypatch.setattr(settings, "BOOTSTRAP_SUPERADMIN_EMAIL", "boss@markt.co")
    monkeypatch.setattr(settings, "BOOTSTRAP_SUPERADMIN_PASSWORD", VALID_PASSWORD)
    monkeypatch.setattr(settings, "BOOTSTRAP_SUPERADMIN_USERNAME", "")
    session = _session(first=None)  # no admin, no user, no clash
    mock_scope.return_value.__enter__.return_value = session

    ensure_bootstrap_admin()

    users = _added_users(session)
    assert users and users[0].admin_role == "super_admin"
    assert users[0].email == "boss@markt.co"


@patch("app.admin.provisioning.session_scope")
def test_bootstrap_skips_when_admin_exists(mock_scope, monkeypatch):
    monkeypatch.setattr(settings, "BOOTSTRAP_SUPERADMIN_EMAIL", "boss@markt.co")
    monkeypatch.setattr(settings, "BOOTSTRAP_SUPERADMIN_PASSWORD", VALID_PASSWORD)
    session = _session(first=MagicMock())  # an admin already exists
    mock_scope.return_value.__enter__.return_value = session

    assert ensure_bootstrap_admin() is None
    assert _added_users(session) == []  # created nobody
