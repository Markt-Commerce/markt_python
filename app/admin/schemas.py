from marshmallow import Schema, fields, validate

from app.users.schemas import NormalisedEmail

from .permissions import AdminRole


class AdminMeSchema(Schema):
    """The signed-in staff member's own admin standing -- a sanity/bootstrap
    endpoint the web admin can hit to render a role-scoped menu."""

    user_id = fields.Str()
    email = fields.Str()
    is_admin = fields.Bool()
    is_super_admin = fields.Bool()
    admin_role = fields.Str(allow_none=True)
    permissions = fields.List(fields.Str())


class AdminLoginSchema(Schema):
    email = NormalisedEmail(required=True)
    password = fields.Str(required=True, load_only=True)


class AdminLoginResponseSchema(AdminMeSchema):
    """/admin/me plus the bearer token, so the console can render the shell
    without a second round trip."""

    access_token = fields.Str()


# --- §1 user management --------------------------------------------------

STATUSES = ["active", "suspended", "banned", "deactivated", "deleted"]
ROLES = ["buyer", "seller", "admin", "staff"]


class AdminUserListQuerySchema(Schema):
    q = fields.Str(
        required=False, metadata={"description": "Search email/username/id/phone"}
    )
    role = fields.Str(required=False, validate=validate.OneOf(ROLES))
    status = fields.Str(required=False, validate=validate.OneOf(STATUSES))
    page = fields.Int(required=False, load_default=1)
    per_page = fields.Int(required=False, load_default=20)


class AdminUserListItemSchema(Schema):
    id = fields.Str()
    email = fields.Str()
    username = fields.Str(allow_none=True)
    phone_number = fields.Str(allow_none=True)
    profile_picture = fields.Str(allow_none=True)
    is_buyer = fields.Bool()
    is_seller = fields.Bool()
    is_admin = fields.Bool()
    admin_role = fields.Str(allow_none=True)
    email_verified = fields.Bool()
    status = fields.Str()
    created_at = fields.Str(allow_none=True)
    last_login_at = fields.Str(allow_none=True)


class AdminBuyerSubSchema(Schema):
    id = fields.Int()
    buyername = fields.Str(allow_none=True)
    is_active = fields.Bool()
    refund_preference = fields.Str(allow_none=True)


class AdminSellerSubSchema(Schema):
    id = fields.Int()
    shop_name = fields.Str(allow_none=True)
    shop_slug = fields.Str(allow_none=True)
    is_active = fields.Bool()
    verification_status = fields.Str(allow_none=True)
    market_verification_status = fields.Str(allow_none=True)


class AdminUserDetailSchema(AdminUserListItemSchema):
    is_active = fields.Bool()
    suspension_reason = fields.Str(allow_none=True)
    ban_reason = fields.Str(allow_none=True)
    suspended_at = fields.Str(allow_none=True)
    banned_at = fields.Str(allow_none=True)
    deactivated_at = fields.Str(allow_none=True)
    deleted_at = fields.Str(allow_none=True)
    buyer = fields.Nested(AdminBuyerSubSchema, allow_none=True)
    seller = fields.Nested(AdminSellerSubSchema, allow_none=True)


class AdminUserListResponseSchema(Schema):
    items = fields.List(fields.Nested(AdminUserListItemSchema))
    page = fields.Int()
    per_page = fields.Int()
    total_items = fields.Int()
    total_pages = fields.Int()


class AdminReasonSchema(Schema):
    """Body for actions that carry an optional operator reason (audited)."""

    reason = fields.Str(
        required=False, allow_none=True, validate=validate.Length(max=255)
    )


class AdminUserEditSchema(Schema):
    phone_number = fields.Str(required=False, validate=validate.Length(max=20))
    username = fields.Str(required=False, validate=validate.Length(min=1, max=50))
    profile_picture = fields.Str(required=False, validate=validate.Length(max=255))


class AdminUserRolesSchema(Schema):
    is_buyer = fields.Bool(required=False, allow_none=True)
    is_seller = fields.Bool(required=False, allow_none=True)


class AdminUserStaffRoleSchema(Schema):
    """Body for setting a staff role. ``null`` removes staff standing."""

    admin_role = fields.Str(
        required=True,
        allow_none=True,
        validate=validate.OneOf([role.value for role in AdminRole]),
    )
    reason = fields.Str(
        required=False, allow_none=True, validate=validate.Length(max=255)
    )


class AdminResendVerificationResponseSchema(Schema):
    sent = fields.Bool()
    email = fields.Str()


# --- §2 seller verification & shop --------------------------------------

SELLER_VERIFICATION_STATUSES = [
    "unverified",
    "pending",
    "verified",
    "rejected",
    "suspended",
]
MARKET_STATUSES = ["unverified", "verified", "flagged"]


class AdminSellerListQuerySchema(Schema):
    q = fields.Str(
        required=False,
        metadata={"description": "Search shop name/slug/owner email/username"},
    )
    verification_status = fields.Str(
        required=False, validate=validate.OneOf(SELLER_VERIFICATION_STATUSES)
    )
    market_status = fields.Str(required=False, validate=validate.OneOf(MARKET_STATUSES))
    is_active = fields.Bool(required=False)
    is_featured = fields.Bool(required=False)
    page = fields.Int(required=False, load_default=1)
    per_page = fields.Int(required=False, load_default=20)


class AdminSellerListItemSchema(Schema):
    id = fields.Int()
    user_id = fields.Str(allow_none=True)
    shop_name = fields.Str(allow_none=True)
    shop_slug = fields.Str(allow_none=True)
    is_active = fields.Bool()
    is_featured = fields.Bool()
    verification_status = fields.Str(allow_none=True)
    market_verification_status = fields.Str(allow_none=True)
    email = fields.Str(allow_none=True)
    username = fields.Str(allow_none=True)
    total_rating = fields.Int(allow_none=True)
    total_raters = fields.Int(allow_none=True)
    created_at = fields.Str(allow_none=True)


class AdminSellerPayoutSchema(Schema):
    bank_code = fields.Str(allow_none=True)
    account_number = fields.Str(allow_none=True)
    account_name = fields.Str(allow_none=True)
    paystack_subaccount_code = fields.Str(allow_none=True)


class AdminSellerMarketSchema(Schema):
    market_id = fields.Int(allow_none=True)
    shop_address = fields.Raw(allow_none=True)
    shop_latitude = fields.Float(allow_none=True)
    shop_longitude = fields.Float(allow_none=True)


class AdminSellerDetailSchema(AdminSellerListItemSchema):
    description = fields.Str(allow_none=True)
    banner_url = fields.Str(allow_none=True)
    policies = fields.Raw(allow_none=True)
    verification_note = fields.Str(allow_none=True)
    payout = fields.Nested(AdminSellerPayoutSchema, allow_none=True)
    market = fields.Nested(AdminSellerMarketSchema, allow_none=True)


class AdminSellerListResponseSchema(Schema):
    items = fields.List(fields.Nested(AdminSellerListItemSchema))
    page = fields.Int()
    per_page = fields.Int()
    total_items = fields.Int()
    total_pages = fields.Int()


class AdminSellerVerifySchema(Schema):
    """Optional note stored as the current verification reason."""

    note = fields.Str(
        required=False, allow_none=True, validate=validate.Length(max=500)
    )


class AdminSellerRejectSchema(Schema):
    reason = fields.Str(required=True, validate=validate.Length(min=1, max=500))


class AdminSellerMarketReviewSchema(Schema):
    status = fields.Str(required=True, validate=validate.OneOf(MARKET_STATUSES))
    reason = fields.Str(
        required=False, allow_none=True, validate=validate.Length(max=255)
    )


class AdminSellerPayoutEditSchema(Schema):
    payout_bank_code = fields.Str(required=False, validate=validate.Length(max=10))
    payout_account_number = fields.Str(required=False, validate=validate.Length(max=20))
    payout_account_name = fields.Str(required=False, validate=validate.Length(max=100))


# ==================== Markt Business verification ====================

BUSINESS_VERIFICATION_STATUSES = ("unverified", "pending", "verified", "rejected")


class AdminBusinessListQuerySchema(Schema):
    q = fields.Str(
        required=False,
        metadata={"description": "Search business name/registration no./owner"},
    )
    verification_status = fields.Str(
        required=False, validate=validate.OneOf(BUSINESS_VERIFICATION_STATUSES)
    )
    page = fields.Int(required=False, load_default=1)
    per_page = fields.Int(required=False, load_default=20)


class AdminBusinessDetailSchema(Schema):
    user_id = fields.Str()
    name = fields.Str()
    business_types = fields.List(fields.Str())
    industry = fields.Str(allow_none=True)
    city = fields.Str(allow_none=True)
    state = fields.Str(allow_none=True)
    registration_number = fields.Str(allow_none=True)
    contact_email = fields.Str(allow_none=True)
    contact_phone = fields.Str(allow_none=True)
    website = fields.Str(allow_none=True)
    verification_status = fields.Str()
    verification_note = fields.Str(allow_none=True)
    is_business = fields.Bool()
    email = fields.Str(allow_none=True)
    username = fields.Str(allow_none=True)
    created_at = fields.Str(allow_none=True)
    updated_at = fields.Str(allow_none=True)


class AdminBusinessListResponseSchema(Schema):
    items = fields.List(fields.Nested(AdminBusinessDetailSchema))
    page = fields.Int()
    per_page = fields.Int()
    total_items = fields.Int()
    total_pages = fields.Int()


# ==================== Admin invites ====================

ADMIN_INVITE_STATUSES = ["pending", "accepted", "revoked", "expired"]


class AdminInviteCreateSchema(Schema):
    email = NormalisedEmail(required=True)
    admin_role = fields.Str(
        required=True,
        validate=validate.OneOf([role.value for role in AdminRole]),
    )


class AdminInviteSchema(Schema):
    id = fields.Int()
    email = fields.Str()
    admin_role = fields.Str()
    status = fields.Str()
    invited_by_id = fields.Str(allow_none=True)
    invited_by_email = fields.Str(allow_none=True)
    accepted_user_id = fields.Str(allow_none=True)
    expires_at = fields.Str(allow_none=True)
    accepted_at = fields.Str(allow_none=True)
    created_at = fields.Str(allow_none=True)
    # Only returned to the creator, on create/resend, as a fallback to the
    # email. Whether the email went out.
    accept_url = fields.Str()
    email_sent = fields.Bool()


class AdminInviteListQuerySchema(Schema):
    status = fields.Str(required=False, validate=validate.OneOf(ADMIN_INVITE_STATUSES))


# ==================== Delivery users (riders) ====================

DELIVERY_VEHICLE_TYPES = ["BIKE", "CAR", "VAN", "TRUCK"]
DELIVERY_STATUSES = ["ACTIVE", "INACTIVE", "SUSPENDED"]


class AdminDeliveryUserSchema(Schema):
    """One delivery user (rider) as the admin console sees it."""

    id = fields.Str()
    name = fields.Str()
    email = fields.Str(allow_none=True)
    phone_number = fields.Str(allow_none=True)
    status = fields.Str()
    vehicle_type = fields.Str(allow_none=True)
    rating = fields.Float(allow_none=True)
    profile_picture = fields.Str(allow_none=True)
    created_at = fields.Str(allow_none=True)


class AdminDeliveryUserListQuerySchema(Schema):
    q = fields.Str(
        required=False, metadata={"description": "Search name, phone or email"}
    )
    status = fields.Str(required=False, validate=validate.OneOf(DELIVERY_STATUSES))
    page = fields.Int(required=False, load_default=1)
    per_page = fields.Int(required=False, load_default=20)


class AdminInviteListResponseSchema(Schema):
    items = fields.List(fields.Nested(AdminInviteSchema))
    
class AdminDeliveryUserListResponseSchema(Schema):
    items = fields.List(fields.Nested(AdminDeliveryUserSchema))
    page = fields.Int()
    per_page = fields.Int()
    total_items = fields.Int()
    total_pages = fields.Int()


class AdminInviteAcceptQuerySchema(Schema):
    token = fields.Str(required=True)


class AdminInviteAcceptPreviewSchema(Schema):
    email = fields.Str()
    admin_role = fields.Str()
    expires_at = fields.Str()
    needs_password = fields.Bool()


class AdminInviteAcceptSchema(Schema):
    token = fields.Str(required=True)
    # Required only for a brand-new account (needs_password in the preview);
    # ignored when the email already has an account. Enforced in the service.
    password = fields.Str(required=False, allow_none=True, load_only=True)
    username = fields.Str(required=False, allow_none=True)


class AdminInviteAcceptResultSchema(Schema):
    email = fields.Str()
    admin_role = fields.Str()
    created = fields.Bool()
    user_id = fields.Str()
class AdminDeliveryUserRegisterSchema(Schema):
    """Body for registering one delivery user. Mirrors the rider app's own
    DeliveryRegisterRequestSchema so the two paths validate identically."""

    name = fields.String(required=True, validate=validate.Length(min=1, max=100))
    phone_number = fields.String(
        required=True, validate=validate.Regexp(r"^\+?\d{10,15}$")
    )
    email = fields.String(required=True, validate=validate.Email())
    vehicle_type = fields.String(
        required=False, validate=validate.OneOf(DELIVERY_VEHICLE_TYPES)
    )


class AdminDeliveryUserBulkRegisterSchema(Schema):
    """Body for registering many delivery users in one request."""

    users = fields.List(
        fields.Nested(AdminDeliveryUserRegisterSchema),
        required=True,
        validate=validate.Length(min=1, max=200),
    )


class AdminDeliveryUserBulkErrorSchema(Schema):
    """One row that could not be registered, by its position in the request."""

    index = fields.Int()
    name = fields.Str(allow_none=True)
    phone_number = fields.Str(allow_none=True)
    email = fields.Str(allow_none=True)
    message = fields.Str()


class AdminDeliveryUserBulkResultSchema(Schema):
    created = fields.List(fields.Nested(AdminDeliveryUserSchema))
    errors = fields.List(fields.Nested(AdminDeliveryUserBulkErrorSchema))
    created_count = fields.Int()
    error_count = fields.Int()
