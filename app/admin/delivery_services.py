"""Admin-side delivery-user (rider) management.

Riders have no self-serve signup: a staff member with ``delivery.register``
creates the DeliveryUser account, and the rider then signs in with phone +
OTP (see app.deliveries.routes DeliveryLogin). This mirrors how the rest of
the admin surface works -- every create is permission-gated at the route and
written to the audit log here, in the same transaction as the account itself.

The actual field rules (phone shape, email, vehicle type) match the rider
app's own DeliveryRegisterRequestSchema, so a rider created by an admin is
indistinguishable from one created any other way.
"""

from math import ceil
from typing import Optional

from app.deliveries.models import DeliveryStatus, DeliveryUser, DeliveryVehicleType
from app.deliveries.services import DeliveryService, _normalize_phone
from app.libs.errors import ConflictError, ValidationError
from app.libs.session import read_scope, session_scope

from .services import AdminAuditService


def _detail(partner: DeliveryUser) -> dict:
    return {
        "id": partner.id,
        "name": partner.name,
        "email": partner.email,
        "phone_number": partner.phone_number,
        "status": partner.status.value if partner.status else None,
        "vehicle_type": (partner.vehicle_type.value if partner.vehicle_type else None),
        "rating": partner.rating,
        "profile_picture": partner.profile_picture,
        "created_at": partner.created_at.isoformat() if partner.created_at else None,
    }


def _clean(data: dict) -> dict:
    """Normalise and check one rider's fields; raise ValidationError if bad.

    Returns the values ready to persist (phone digits-only, email lower-cased,
    vehicle type resolved to an enum member). Does no DB work, so it is safe
    to call per row in a bulk request before touching the session.
    """
    phone = _normalize_phone(data.get("phone_number") or "")
    if (
        not phone
        or not phone.isdigit()
        or len(phone) < DeliveryService.PHONE_MIN_LEN
        or len(phone) > DeliveryService.PHONE_MAX_LEN
    ):
        raise ValidationError("Invalid phone number format")

    email = (data.get("email") or "").strip().lower()
    if not email or "@" not in email:
        raise ValidationError("Invalid email format")

    name = (data.get("name") or "").strip()
    if not name:
        raise ValidationError("Name is required")

    raw_vehicle = (data.get("vehicle_type") or "").upper()
    if raw_vehicle and raw_vehicle not in DeliveryVehicleType.__members__:
        raise ValidationError("Invalid vehicle type")
    vehicle = (
        DeliveryVehicleType[raw_vehicle] if raw_vehicle else DeliveryVehicleType.BIKE
    )

    return {"phone": phone, "email": email, "name": name, "vehicle": vehicle}


def _create(session, cleaned: dict) -> DeliveryUser:
    """Persist one rider on the caller's session. Caller must have cleaned
    the input and is responsible for the audit row and the commit."""
    existing = (
        session.query(DeliveryUser)
        .filter(
            (DeliveryUser.phone_number == cleaned["phone"])
            | (DeliveryUser.email == cleaned["email"])
        )
        .first()
    )
    if existing:
        raise ConflictError(
            "A delivery user with this phone number or email already exists"
        )

    partner = DeliveryUser(
        phone_number=cleaned["phone"],
        email=cleaned["email"],
        name=cleaned["name"],
        # New riders start INACTIVE until onboarding; INACTIVE still signs in
        # (only SUSPENDED is blocked -- see DeliveryUser.is_active).
        status=DeliveryStatus.INACTIVE,
        vehicle_type=cleaned["vehicle"],
    )
    session.add(partner)
    session.flush()  # assign the DEL_ id before we audit and serialise it
    return partner


class AdminDeliveryService:
    @staticmethod
    def list_delivery_users(
        q: Optional[str] = None,
        status: Optional[str] = None,
        page: int = 1,
        per_page: int = 20,
    ) -> dict:
        page = max(1, int(page or 1))
        per_page = min(100, max(1, int(per_page or 20)))

        with read_scope() as session:
            query = session.query(DeliveryUser)
            if q:
                like = f"%{q.strip()}%"
                query = query.filter(
                    (DeliveryUser.name.ilike(like))
                    | (DeliveryUser.phone_number.ilike(like))
                    | (DeliveryUser.email.ilike(like))
                    | (DeliveryUser.id.ilike(like))
                )
            if status and status in DeliveryStatus.__members__:
                query = query.filter(DeliveryUser.status == DeliveryStatus[status])

            total = query.order_by(None).count()
            rows = (
                query.order_by(DeliveryUser.created_at.desc())
                .limit(per_page)
                .offset((page - 1) * per_page)
                .all()
            )
            items = [_detail(p) for p in rows]

        return {
            "items": items,
            "page": page,
            "per_page": per_page,
            "total_items": total,
            "total_pages": ceil(total / per_page) if total else 0,
        }

    @staticmethod
    def register(actor, data: dict) -> dict:
        """Register one delivery user and audit it in the same transaction."""
        cleaned = _clean(data)
        with session_scope() as session:
            partner = _create(session, cleaned)
            AdminAuditService.record(
                session,
                actor,
                "delivery.register",
                target_type="delivery_user",
                target_id=partner.id,
                after={
                    "name": partner.name,
                    "email": partner.email,
                    "phone_number": partner.phone_number,
                    "vehicle_type": (
                        partner.vehicle_type.value if partner.vehicle_type else None
                    ),
                },
            )
            return _detail(partner)

    @staticmethod
    def bulk_register(actor, rows: list) -> dict:
        """Register many delivery users, reporting per-row outcomes.

        One transaction: valid rows are created and audited together; a row
        that fails validation or clashes (with the DB or an earlier row in the
        same request) is skipped and reported, without aborting the batch.
        """
        created: list = []
        errors: list = []
        seen_phones: set = set()
        seen_emails: set = set()

        with session_scope() as session:
            for index, row in enumerate(rows):
                row = row or {}
                try:
                    cleaned = _clean(row)
                    if cleaned["phone"] in seen_phones:
                        raise ConflictError(
                            "Duplicate phone number within this request"
                        )
                    if cleaned["email"] in seen_emails:
                        raise ConflictError("Duplicate email within this request")

                    partner = _create(session, cleaned)
                    seen_phones.add(cleaned["phone"])
                    seen_emails.add(cleaned["email"])
                    AdminAuditService.record(
                        session,
                        actor,
                        "delivery.register",
                        target_type="delivery_user",
                        target_id=partner.id,
                        reason="bulk register",
                        after={
                            "name": partner.name,
                            "email": partner.email,
                            "phone_number": partner.phone_number,
                            "vehicle_type": (
                                partner.vehicle_type.value
                                if partner.vehicle_type
                                else None
                            ),
                        },
                    )
                    created.append(_detail(partner))
                except (ValidationError, ConflictError) as e:
                    errors.append(
                        {
                            "index": index,
                            "name": row.get("name"),
                            "phone_number": row.get("phone_number"),
                            "email": row.get("email"),
                            "message": getattr(e, "message", str(e)),
                        }
                    )

        return {
            "created": created,
            "errors": errors,
            "created_count": len(created),
            "error_count": len(errors),
        }
