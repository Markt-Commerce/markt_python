"""Admin-side delivery-user (rider) registration.

Service tests with mocked session scopes, plus HTTP tests for the permission
gates. Mirrors tests/test_admin_users.py. Runs in the Docker/CI env -- these
import the full ORM stack.
"""

from unittest.mock import MagicMock, patch

import pytest

from main.setup import create_app

from app.admin.delivery_services import AdminDeliveryService
from app.deliveries.models import DeliveryStatus, DeliveryVehicleType
from app.libs.errors import ConflictError, ValidationError


def _actor(**kwargs):
    actor = MagicMock()
    actor.is_authenticated = True
    actor.id = kwargs.get("id", "ADM_1")
    actor.admin_role = kwargs.get("admin_role", "logistics")
    actor.is_admin = kwargs.get("is_admin", False)
    return actor


def _mock_session(existing=None):
    """A session whose uniqueness probe returns ``existing`` (None = free)."""
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = existing
    return session


def _patch_scope(mock_scope, session):
    mock_scope.return_value.__enter__.return_value = session


VALID = {
    "name": "Ada Rider",
    "phone_number": "+2348012345678",
    "email": "Ada@Example.com",
    "vehicle_type": "CAR",
}


# --- service: single register --------------------------------------------


@patch("app.admin.delivery_services.session_scope")
def test_register_creates_rider_normalised_and_audits(mock_scope):
    session = _mock_session(existing=None)
    _patch_scope(mock_scope, session)

    result = AdminDeliveryService.register(_actor(), dict(VALID))

    # Phone stored digits-only; email lower-cased; new riders start INACTIVE.
    partner = session.add.call_args_list[0].args[0]
    assert partner.phone_number == "2348012345678"
    assert partner.email == "ada@example.com"
    assert partner.status == DeliveryStatus.INACTIVE
    assert partner.vehicle_type == DeliveryVehicleType.CAR
    assert result["status"] == "INACTIVE"
    assert result["vehicle_type"] == "CAR"

    # An audit row is written on the same session as the account.
    audit = session.add.call_args_list[1].args[0]
    assert audit.action == "delivery.register"
    assert audit.target_type == "delivery_user"


@patch("app.admin.delivery_services.session_scope")
def test_register_defaults_vehicle_to_bike(mock_scope):
    _patch_scope(mock_scope, _mock_session(existing=None))
    data = {k: v for k, v in VALID.items() if k != "vehicle_type"}
    result = AdminDeliveryService.register(_actor(), data)
    assert result["vehicle_type"] == "BIKE"


@patch("app.admin.delivery_services.session_scope")
def test_register_rejects_bad_phone(mock_scope):
    _patch_scope(mock_scope, _mock_session(existing=None))
    with pytest.raises(ValidationError):
        AdminDeliveryService.register(_actor(), {**VALID, "phone_number": "123"})


@patch("app.admin.delivery_services.session_scope")
def test_register_rejects_duplicate(mock_scope):
    _patch_scope(mock_scope, _mock_session(existing=MagicMock()))
    with pytest.raises(ConflictError):
        AdminDeliveryService.register(_actor(), dict(VALID))


# --- service: bulk register ----------------------------------------------


@patch("app.admin.delivery_services.session_scope")
def test_bulk_register_reports_per_row_outcomes(mock_scope):
    # No existing rows in the DB; the clash is a repeat within the request.
    _patch_scope(mock_scope, _mock_session(existing=None))
    rows = [
        {"name": "A", "phone_number": "2348000000001", "email": "a@x.co"},
        {"name": "B", "phone_number": "bad", "email": "b@x.co"},  # invalid phone
        {"name": "C", "phone_number": "2348000000001", "email": "c@x.co"},  # dup phone
    ]

    result = AdminDeliveryService.bulk_register(_actor(), rows)

    assert result["created_count"] == 1
    assert result["error_count"] == 2
    bad_indexes = {e["index"] for e in result["errors"]}
    assert bad_indexes == {1, 2}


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


def test_register_requires_auth(client):
    assert client.post("/api/v1/admin/delivery-users", json=VALID).status_code == 401


@patch("flask_login.utils._get_user")
def test_register_forbidden_without_permission(mock_get_user, client):
    # Support holds no delivery permission -- the gate must reject.
    mock_get_user.return_value = _authed(is_admin=False, admin_role="support")
    resp = client.post("/api/v1/admin/delivery-users", json=VALID)
    assert resp.status_code == 403


@patch("app.admin.delivery_services.AdminDeliveryService.register")
@patch("flask_login.utils._get_user")
def test_logistics_can_register(mock_get_user, mock_register, client):
    mock_get_user.return_value = _authed(is_admin=False, admin_role="logistics")
    mock_register.return_value = {
        "id": "DEL_1",
        "name": "Ada Rider",
        "email": "ada@example.com",
        "phone_number": "2348012345678",
        "status": "INACTIVE",
        "vehicle_type": "CAR",
        "rating": None,
        "profile_picture": None,
        "created_at": None,
    }
    resp = client.post("/api/v1/admin/delivery-users", json=VALID)
    assert resp.status_code == 201
    assert resp.get_json()["id"] == "DEL_1"


@patch("flask_login.utils._get_user")
def test_public_rider_self_register_is_closed(mock_get_user, client):
    """The old open rider signup now needs delivery.register too."""
    mock_get_user.return_value = _authed(is_admin=False, admin_role=None)
    resp = client.post("/api/v1/deliveries/auth/register", json=VALID)
    assert resp.status_code == 403
