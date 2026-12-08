"""The fan-out client: everything the bot sends to the shared conversation reaches every member."""
import threading
from typing import Dict, List, Optional, Set, Tuple

from src.bot.client import TelegramBotClient
from src.bot.fanout import FanoutClient
from tests.fake_telegram import FakeTelegram

OWNER, SECOND, THIRD = 100, 200, 300


class StubClient:
    """Records calls; ``fail`` lists chats whose sends fail (None)."""

    def __init__(self) -> None:
        self.calls: List[Tuple] = []
        self.fail: Set[int] = set()
        self._next: Dict[int, int] = {}
        self.extra_attribute = "passed through"

    def send_message(self, chat_id: int, text: str, reply_markup: Optional[dict] = None) -> Optional[int]:
        self.calls.append(("send", chat_id, text, reply_markup))
        if chat_id in self.fail:
            return None
        self._next[chat_id] = self._next.get(chat_id, chat_id * 10) + 1
        return self._next[chat_id]

    def edit_message_text(self, chat_id, message_id, text, reply_markup=None) -> bool:
        self.calls.append(("edit_text", chat_id, message_id, text, reply_markup))
        return chat_id not in self.fail

    def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None) -> bool:
        self.calls.append(("edit_markup", chat_id, message_id, reply_markup))
        return chat_id not in self.fail

    def answer_callback_query(self, callback_query_id, text=None) -> bool:
        self.calls.append(("answer", callback_query_id))
        return True


def _fanout(others=(SECOND, THIRD), **kwargs) -> Tuple[FanoutClient, StubClient]:
    inner = StubClient()
    client = FanoutClient(inner, **kwargs)
    client.set_members(OWNER, others)
    return client, inner


def test_send_to_the_shared_chat_reaches_every_member_owner_first():
    client, inner = _fanout()
    markup = {"inline_keyboard": [[{"text": "Confirm", "callback_data": "pc:x"}]]}

    logical = client.send_message(OWNER, "<b>hi</b>", markup)

    assert logical == OWNER * 10 + 1  # the owner's message id is the id the rest of the bot keeps
    assert inner.calls == [
        ("send", OWNER, "<b>hi</b>", markup),
        ("send", SECOND, "<b>hi</b>", markup),
        ("send", THIRD, "<b>hi</b>", markup),
    ]


def test_send_to_another_chat_and_with_one_member_passes_through():
    client, inner = _fanout()
    assert client.send_message(SECOND, "direct") == SECOND * 10 + 1
    assert inner.calls == [("send", SECOND, "direct", None)]

    alone, inner_alone = _fanout(others=())
    alone.send_message(OWNER, "x")
    assert inner_alone.calls == [("send", OWNER, "x", None)]

    unset = FanoutClient(StubClient())  # no members known yet: a plain client
    assert unset.send_message(OWNER, "x") == OWNER * 10 + 1


def test_clearing_buttons_and_editing_reach_every_copy():
    client, inner = _fanout()
    logical = client.send_message(OWNER, "proposal", {"inline_keyboard": []})
    inner.calls.clear()

    assert client.edit_message_reply_markup(OWNER, logical) is True
    assert client.edit_message_text(OWNER, logical, "new", None) is True

    assert inner.calls == [
        ("edit_markup", OWNER, logical, None),
        ("edit_markup", SECOND, SECOND * 10 + 1, None),
        ("edit_markup", THIRD, THIRD * 10 + 1, None),
        ("edit_text", OWNER, logical, "new", None),
        ("edit_text", SECOND, SECOND * 10 + 1, "new", None),
        ("edit_text", THIRD, THIRD * 10 + 1, "new", None),
    ]


def test_edit_of_an_unknown_message_touches_only_that_chat():
    client, inner = _fanout()
    client.edit_message_reply_markup(OWNER, 999)
    assert inner.calls == [("edit_markup", OWNER, 999, None)]


def test_resolve_maps_a_members_copy_back_to_the_shared_id():
    client, _ = _fanout()
    logical = client.send_message(OWNER, "x", {"inline_keyboard": []})

    assert client.resolve(OWNER, logical) == logical
    assert client.resolve(SECOND, SECOND * 10 + 1) == logical
    assert client.resolve(THIRD, THIRD * 10 + 1) == logical
    assert client.resolve(SECOND, 12345) is None  # unknown (e.g. sent before a restart)
    assert client.resolve(SECOND, None) is None
    assert client.resolve(OWNER, None) is None


def test_failed_owner_send_returns_none_and_failed_copies_are_skipped():
    client, inner = _fanout()
    inner.fail = {OWNER}
    assert client.send_message(OWNER, "x") is None
    assert [c[1] for c in inner.calls] == [OWNER, SECOND, THIRD]  # the others still get it

    inner.fail = {SECOND}
    inner.calls.clear()
    logical = client.send_message(OWNER, "y")
    assert logical is not None
    inner.calls.clear()
    client.edit_message_reply_markup(OWNER, logical)
    assert [c[1] for c in inner.calls] == [OWNER, THIRD]


def test_the_copy_map_is_bounded():
    client, inner = _fanout(others=(SECOND,), max_tracked=3)
    ids = [client.send_message(OWNER, str(i)) for i in range(5)]

    assert client.resolve(SECOND, SECOND * 10 + 1) is None  # the oldest two were forgotten
    assert client.resolve(SECOND, SECOND * 10 + 2) is None
    assert client.resolve(SECOND, SECOND * 10 + 5) == ids[-1]
    inner.calls.clear()
    client.edit_message_reply_markup(OWNER, ids[0])
    assert inner.calls == [("edit_markup", OWNER, ids[0], None)]


def test_set_members_changes_the_recipients_and_keeps_known_copies():
    client, inner = _fanout(others=(SECOND,))
    logical = client.send_message(OWNER, "x")
    client.set_members(OWNER, (THIRD,))
    inner.calls.clear()

    client.send_message(OWNER, "y")
    assert [c[1] for c in inner.calls] == [OWNER, THIRD]
    assert client.members() == (OWNER, (THIRD,))
    assert client.resolve(SECOND, SECOND * 10 + 1) is None  # a removed member's copies no longer resolve
    assert logical is not None


def test_owner_is_never_its_own_copy():
    client, inner = _fanout(others=(OWNER, SECOND, SECOND))
    client.send_message(OWNER, "x")
    assert [c[1] for c in inner.calls] == [OWNER, SECOND]


def test_other_methods_pass_through():
    client, inner = _fanout()
    assert client.answer_callback_query("cb1") is True
    assert client.extra_attribute == "passed through"
    assert inner.calls == [("answer", "cb1")]


def test_works_with_the_real_client_and_concurrent_senders():
    fake = FakeTelegram()
    client = FanoutClient(TelegramBotClient("t", transport=fake.transport))
    client.set_members(OWNER, (SECOND,))

    threads = [threading.Thread(target=client.send_message, args=(OWNER, f"m{i}")) for i in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)

    sends = fake.calls("sendMessage")
    assert len(sends) == 20
    assert sorted(b["chat_id"] for b in sends) == [OWNER] * 10 + [SECOND] * 10
