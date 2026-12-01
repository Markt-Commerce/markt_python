"""Price offers in chat, end to end at the service/schema level.

Every step used to fail: no ChatOffer row was created, responses stored
"accept"/"reject" verbatim, anyone (including the sender) could answer, an
answer could be changed, and the list schema dropped the inline offer.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from marshmallow import ValidationError as MarshmallowValidationError

from app.chats.models import ChatOffer, ChatRoom
from app.chats.schemas import ChatMessageSchema, OfferResponseSchema, SendMessageSchema
from app.chats.services import ChatService
from app.libs.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    ValidationError,
)

BUYER, SELLER = "USR_B", "USR_S"


def _offer(status="pending", sender=SELLER):
    return SimpleNamespace(
        id=11,
        status=status,
        message=SimpleNamespace(room_id=7, sender_id=sender),
    )


def _room():
    return SimpleNamespace(
        id=7,
        buyer_id=BUYER,
        seller_id=SELLER,
        unread_count_buyer=0,
        unread_count_seller=0,
        last_message_at=None,
    )


def _session(offer, room):
    session = MagicMock()

    def query(model, *a):
        q = MagicMock()
        if model is ChatOffer:
            q.join.return_value.filter.return_value.first.return_value = offer
        elif model is ChatRoom:
            q.filter.return_value.first.return_value = room
        return q

    session.query.side_effect = query

    # flush assigns the response message an id/created_at like the DB would
    def add(obj):
        if getattr(obj, "message_type", None) == "offer_response":
            obj.id = 99
            obj.created_at = None

    session.add.side_effect = add
    return session


def _respond(offer, room, user, response, message=None):
    session = _session(offer, room)
    with patch("app.chats.services.session_scope") as scope, patch(
        "app.chats.services.NotificationService.create_notification"
    ):
        scope.return_value.__enter__.return_value = session
        return (
            ChatService.respond_to_offer(
                offer_id=11, user_id=user, response=response, message=message
            ),
            session,
        )


@pytest.mark.parametrize(
    "sent,stored",
    [
        ("accept", "accepted"),
        ("reject", "rejected"),
        ("accepted", "accepted"),
        ("REJECTED", "rejected"),
    ],
)
def test_response_is_stored_as_a_status(sent, stored):
    offer = _offer()
    result, _ = _respond(offer, _room(), BUYER, sent)
    assert offer.status == stored
    assert (
        result["status"] == stored
        and result["offer_id"] == 11
        and result["room_id"] == 7
    )


def test_result_is_plain_data_with_the_response_message():
    result, _ = _respond(_offer(), _room(), BUYER, "accept", message="Deal!")
    msg = result["message"]
    assert isinstance(msg, dict)
    assert msg["message_type"] == "offer_response" and msg["content"] == "Deal!"
    assert msg["message_data"] == {"offer_id": 11, "response": "accepted"}


def test_unknown_response_is_rejected_before_touching_the_db():
    with patch("app.chats.services.session_scope") as scope:
        with pytest.raises(ValidationError):
            ChatService.respond_to_offer(offer_id=11, user_id=BUYER, response="counter")
        scope.assert_not_called()


def test_sender_cannot_answer_their_own_offer():
    with pytest.raises(ForbiddenError):
        _respond(_offer(sender=SELLER), _room(), SELLER, "accept")


def test_outsider_cannot_answer():
    with pytest.raises(ForbiddenError):
        _respond(_offer(), _room(), "USR_X", "accept")


def test_an_answered_offer_is_final():
    offer = _offer(status="accepted")
    with pytest.raises(ConflictError):
        _respond(offer, _room(), BUYER, "reject")
    assert offer.status == "accepted"


def test_missing_offer_is_not_found():
    with pytest.raises(NotFoundError):
        _respond(None, _room(), BUYER, "accept")


def test_answering_bumps_the_other_sides_unread_count():
    room = _room()
    _respond(_offer(), room, BUYER, "accept")
    assert room.unread_count_seller == 1 and room.unread_count_buyer == 0


# --- schemas -------------------------------------------------------------------


def test_video_is_an_accepted_message_type():
    data = SendMessageSchema().load(
        {
            "content": "https://x/v.mp4",
            "message_type": "video",
            "message_data": {"url": "https://x/v.mp4"},
        }
    )
    assert data["message_type"] == "video"


def test_list_schema_keeps_the_inline_offer():
    dumped = ChatMessageSchema().dump(
        {
            "id": 1,
            "room_id": 7,
            "sender_id": SELLER,
            "sender": {"id": SELLER, "username": "s"},
            "content": "Offered",
            "message_type": "offer",
            "offer": {"id": 11, "price": 15000.0, "status": "pending"},
            "created_at": None,
        }
    )
    assert dumped["offer"] == {"id": 11, "price": 15000.0, "status": "pending"}


def test_offer_response_schema():
    assert OfferResponseSchema().load({"response": "accept"})["response"] == "accept"
    with pytest.raises(MarshmallowValidationError):
        OfferResponseSchema().load({"response": "counter"})
