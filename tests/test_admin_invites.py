"""Admin invites (app/admin/invites.py).

Service tests with mocked session scopes, plus HTTP tests for the permission
gates (create/revoke are super_admin-only; accept is public, token-only).
Mirrors tests/test_admin_users.py. Runs in the Docker/CI env.
"""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from main.setup import create_app

from app.admin.invites import AdminInviteService
from app.admin.models import AdminInvite
from app.libs.errors import NotFoundError, ValidationError

VALID_PASSWORD = "Sup3rSecret"


def _actor(**kwargs):
    actor = MagicMock()
    actor.is_authenticated = True
    actor.id = kwargs.get("id", "ADM_0")
    actor.is_admin = kwargs.get("is_admin", True)
    actor.admin_role = kwargs.get("admin_role", "super_admin")
    return actor


def _pending_invite(**kwargs):
    inv = AdminInvite(
        email=kwargs.get("email", "new@markt.co"),
        admin_role=kwargs.get("admin_role", "support"),
        token_hash=kwargs.get("token_hash", "hash"),
        status="pending",
        expires_at=datetime.utcnow() + timedelta(hours=1),
    )
    inv.id = kwargs.get("id", 1)
    return inv


# --- create ---------------------------------------------------------------


@patch("app.admin.invites.email_service")
@patch("app.admin.invites.session_scope")
def test_create_supersedes_pending_and_audits(mock_scope, mock_email):
    mock_email.send_email.return_value = True
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = None  # no user
    old = _pending_invite(email="x@y.co")
    session.query.return_value.filter.return_value.all.return_value = [old]
    mock_scope.return_value.__enter__.return_value = session

    result = AdminInviteService.create(_actor(), "X@Y.co", "support")

    assert old.status == "revoked"  # earlier pending invite superseded
    assert result["email"] == "x@y.co" and result["admin_role"] == "support"
    assert result["email_sent"] is True
    assert "accept_url" in result
    adds = [c.args[0] for c in session.add.call_args_list]
    assert any(isinstance(a, AdminInvite) for a in adds)
    assert any(getattr(a, "action", None) == "admin.invite_create" for a in adds)


@patch("app.admin.invites.session_scope")
def test_create_rejects_unknown_role(mock_scope):
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = None
    session.query.return_value.filter.return_value.all.return_value = []
    mock_scope.return_value.__enter__.return_value = session
    with pytest.raises(ValidationError):
        AdminInviteService.create(_actor(), "a@b.co", "emperor")


# --- revoke ---------------------------------------------------------------


@patch("app.admin.invites.session_scope")
def test_revoke_pending(mock_scope):
    inv = _pending_invite()
    session = MagicMock()
    session.query.return_value.get.return_value = inv
    mock_scope.return_value.__enter__.return_value = session

    result = AdminInviteService.revoke(_actor(), 1)
    assert inv.status == "revoked"
    assert result["status"] == "revoked"


@patch("app.admin.invites.session_scope")
def test_revoke_rejects_non_pending(mock_scope):
    inv = _pending_invite()
    inv.status = "accepted"
    session = MagicMock()
    session.query.return_value.get.return_value = inv
    mock_scope.return_value.__enter__.return_value = session
    with pytest.raises(ValidationError):
        AdminInviteService.revoke(_actor(), 1)


# --- accept ---------------------------------------------------------------


@patch("app.admin.invites.session_scope")
def test_accept_rejects_bad_token(mock_scope):
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = None
    mock_scope.return_value.__enter__.return_value = session
    with pytest.raises(ValidationError):
        AdminInviteService.accept("nope", password=VALID_PASSWORD)


@patch("app.admin.invites.session_scope")
def test_accept_creates_new_account(mock_scope):
    invite = _pending_invite(email="new@markt.co", admin_role="support", id=7)
    session = MagicMock()
    # First .first() returns the invite; every later lookup (user by email,
    # username clash) returns None so a fresh account is created.
    calls = {"n": 0}

    def first_side(*a, **k):
        calls["n"] += 1
        return invite if calls["n"] == 1 else None

    session.query.return_value.filter.return_value.first.side_effect = first_side
    mock_scope.return_value.__enter__.return_value = session

    result = AdminInviteService.accept("rawtoken", password=VALID_PASSWORD)

    assert result["created"] is True
    assert result["admin_role"] == "support"
    assert result["email"] == "new@markt.co"
    assert invite.status == "accepted" and invite.accepted_at is not None
    added = [c.args[0] for c in session.add.call_args_list]
    assert any(getattr(a, "action", None) == "admin.invite_accept" for a in added)


# --- preview --------------------------------------------------------------


@patch("app.admin.invites.read_scope")
def test_preview_rejects_bad_token(mock_read):
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = None
    mock_read.return_value.__enter__.return_value = session
    with pytest.raises(NotFoundError):
        AdminInviteService.preview("nope")


# --- HTTP: permission gates -----------------------------------------------


@pytest.fixture
def client():
    flask_app, _socketio = create_app()
    flask_app.config["TESTING"] = True
    return flask_app.test_client()


def _authed(**kwargs):
    user = MagicMock()
    user.is_authenticated = True
    for k, v in kwargs.items():
        setattr(user, k, v)
    return user


def test_create_requires_auth(client):
    resp = client.post(
        "/api/v1/admin/invites", json={"email": "a@b.co", "admin_role": "support"}
    )
    assert resp.status_code == 401


@patch("flask_login.utils._get_user")
def test_create_forbidden_for_scoped_staff(mock_get_user, client):
    # Support does not hold user.manage_staff -- only super_admin does.
    mock_get_user.return_value = _authed(is_admin=False, admin_role="support")
    resp = client.post(
        "/api/v1/admin/invites", json={"email": "a@b.co", "admin_role": "support"}
    )
    assert resp.status_code == 403


@patch("app.admin.invites.AdminInviteService.create")
@patch("flask_login.utils._get_user")
def test_super_admin_can_create(mock_get_user, mock_create, client):
    mock_get_user.return_value = _authed(is_admin=True, admin_role="super_admin")
    mock_create.return_value = {
        "id": 1,
        "email": "a@b.co",
        "admin_role": "support",
        "status": "pending",
        "accept_url": "https://admin.example/accept-invite?token=x",
        "email_sent": True,
    }
    resp = client.post(
        "/api/v1/admin/invites", json={"email": "a@b.co", "admin_role": "support"}
    )
    assert resp.status_code == 201
    assert resp.get_json()["email"] == "a@b.co"


@patch("app.admin.invites.AdminInviteService.accept")
def test_accept_is_public(mock_accept, client):
    # No auth header at all: the token is the only credential.
    mock_accept.return_value = {
        "email": "a@b.co",
        "admin_role": "support",
        "created": True,
        "user_id": "USR_1",
    }
    resp = client.post(
        "/api/v1/admin/invites/accept",
        json={"token": "t", "password": VALID_PASSWORD},
    )
    assert resp.status_code == 200
    assert resp.get_json()["created"] is True
