"""Fan-out of the shared conversation: what the bot sends to the owner's chat reaches every member.

Several people can pair with the bot; they share one profile and one conversation, keyed by the owner's chat
id (the first pairing). The poller rewrites every accepted update to that chat id, so the rest of the bot
keeps talking to one chat. This client wraps ``TelegramBotClient`` with the same interface: a message sent to
the owner's chat is sent to the owner first and then copied to every other member; the owner's message id is
the id the rest of the bot keeps (the logical id). Edits of a logical id (removing buttons, editing text)
reach every copy, and ``resolve`` maps a member's copy back to the logical id when a member presses a button.

The copy map lives in memory only and is bounded (``MAX_TRACKED``): after a restart, or for a message older
than the window, an edit reaches the owner's message only, and a button pressed on such a copy resolves to
None. Sends to any other chat id, and every other method, pass straight through. Nothing here logs text.
"""
import threading
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Sequence, Tuple

MAX_TRACKED = 1000


class FanoutClient:
    def __init__(self, inner: Any, *, max_tracked: int = MAX_TRACKED):
        self._inner = inner
        self._max_tracked = max(1, int(max_tracked))
        self._lock = threading.Lock()  # guards the members and the maps; no network call runs under it
        self._owner: Optional[int] = None
        self._others: Tuple[int, ...] = ()
        self._copies: "OrderedDict[int, Dict[int, int]]" = OrderedDict()  # logical id -> {chat: copy id}
        self._reverse: Dict[Tuple[int, int], int] = {}  # (member chat, copy id) -> logical id

    @property
    def inner(self) -> Any:
        return self._inner

    def __getattr__(self, name: str) -> Any:  # get_updates, answer_callback_query, downloads, ...
        return getattr(self._inner, name)

    # --- members -------------------------------------------------------------------------------

    def set_members(self, owner_chat: Optional[int], others: Sequence[int]) -> None:
        unique: List[int] = []
        for chat in others:
            if chat != owner_chat and chat not in unique:
                unique.append(int(chat))
        with self._lock:
            self._owner = owner_chat
            self._others = tuple(unique)

    def members(self) -> Tuple[Optional[int], Tuple[int, ...]]:
        with self._lock:
            return self._owner, self._others

    def _targets(self, chat_id: int) -> Tuple[int, ...]:
        with self._lock:
            return self._others if self._owner is not None and chat_id == self._owner else ()

    # --- the copy map --------------------------------------------------------------------------

    def _remember(self, logical: int, copies: Dict[int, int]) -> None:
        with self._lock:
            old = self._copies.pop(logical, None)
            for chat, copy_id in (old or {}).items():
                self._reverse.pop((chat, copy_id), None)
            self._copies[logical] = copies
            for chat, copy_id in copies.items():
                self._reverse[(chat, copy_id)] = logical
            while len(self._copies) > self._max_tracked:
                _, evicted = self._copies.popitem(last=False)
                for chat, copy_id in evicted.items():
                    self._reverse.pop((chat, copy_id), None)

    def _copies_of(self, chat_id: int, message_id: int) -> List[Tuple[int, int]]:
        with self._lock:
            if self._owner is None or chat_id != self._owner:
                return []
            copies = self._copies.get(message_id, {})
            return [(chat, copy_id) for chat, copy_id in copies.items() if chat in self._others]

    def resolve(self, chat_id: int, message_id: Optional[int]) -> Optional[int]:
        """The logical id of ``message_id`` in ``chat_id`` (a member's copy), or None when it is unknown."""
        if message_id is None:
            return None
        with self._lock:
            if self._owner is not None and chat_id == self._owner:
                return message_id
            if chat_id not in self._others:
                return None
            return self._reverse.get((chat_id, message_id))

    # --- sending -------------------------------------------------------------------------------

    def send_message(self, chat_id: int, text: str, reply_markup: Optional[dict] = None) -> Optional[int]:
        """Send to ``chat_id``; for the shared chat also to every other member. Returns the owner's id."""
        others = self._targets(chat_id)
        logical = self._inner.send_message(chat_id, text, reply_markup)
        copies: Dict[int, int] = {}
        for other in others:
            copy_id = self._inner.send_message(other, text, reply_markup)
            if copy_id is not None:
                copies[other] = copy_id
        if logical is not None and copies:
            self._remember(logical, copies)
        return logical

    def edit_message_text(
        self, chat_id: int, message_id: int, text: str, reply_markup: Optional[dict] = None
    ) -> bool:
        result = self._inner.edit_message_text(chat_id, message_id, text, reply_markup)
        for other, copy_id in self._copies_of(chat_id, message_id):
            self._inner.edit_message_text(other, copy_id, text, reply_markup)
        return result

    def edit_message_reply_markup(
        self, chat_id: int, message_id: int, reply_markup: Optional[dict] = None
    ) -> bool:
        result = self._inner.edit_message_reply_markup(chat_id, message_id, reply_markup)
        for other, copy_id in self._copies_of(chat_id, message_id):
            self._inner.edit_message_reply_markup(other, copy_id, reply_markup)
        return result
