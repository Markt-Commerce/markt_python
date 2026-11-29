"""Reactions ride along on the message list, batched in one query.

Socket-less clients (the web) read them on every poll; the app already looks
for message_data.reactions.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from app.chats.services import ChatService


def _session(rows):
    session = MagicMock()
    session.query.return_value.filter.return_value.all.return_value = rows
    return session


def test_groups_counts_and_marks_the_viewer():
    heart = SimpleNamespace(value="HEART")
    fire = SimpleNamespace(value="FIRE")
    rows = [
        (1, heart, "USR_A"),
        (1, heart, "USR_B"),
        (1, fire, "USR_A"),
        (2, heart, "USR_C"),
    ]
    out = ChatService._batch_reactions(_session(rows), [1, 2, 3], user_id="USR_B")

    by_type = {r["reaction_type"]: r for r in out[1]}
    assert by_type["HEART"] == {
        "reaction_type": "HEART",
        "count": 2,
        "has_reacted": True,
    }
    assert by_type["FIRE"] == {
        "reaction_type": "FIRE",
        "count": 1,
        "has_reacted": False,
    }
    assert out[2] == [{"reaction_type": "HEART", "count": 1, "has_reacted": False}]
    assert 3 not in out


def test_one_query_and_no_query_for_an_empty_page():
    session = _session([])
    ChatService._batch_reactions(session, [1, 2, 3], user_id="U")
    assert session.query.call_count == 1

    empty = MagicMock()
    assert ChatService._batch_reactions(empty, [], user_id="U") == {}
    empty.query.assert_not_called()


def test_plain_string_reaction_types_work_too():
    out = ChatService._batch_reactions(_session([(5, "STAR", "U")]), [5], user_id="U")
    assert out[5] == [{"reaction_type": "STAR", "count": 1, "has_reacted": True}]
