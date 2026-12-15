"""Telegram updates as plain data: parsing never raises and never keeps more than the bot needs."""
import re
from dataclasses import dataclass
from typing import Any, Optional

_COMMAND_RE = re.compile(r"/([A-Za-z0-9_]{1,32})(?:@[A-Za-z0-9_]{1,64})?(?=\s|$)")
# Logged on rejected updates, so only values from this closed set are ever kept.
_FORWARD_KEYS = ("forward_origin", "forward_date", "forward_from", "forward_from_chat", "forward_sender_name")
_CHAT_TYPES = {"private", "group", "supergroup", "channel", "sender"}
_USERNAME_RE = re.compile(r"[A-Za-z0-9_]{4,32}")
MAX_SENDER_NAME = 40
MAX_BUTTON_LABEL = 64


MAX_FILE_NAME = 255


@dataclass(frozen=True)
class DocumentRef:
    """The document attached to a message (an upload); the bytes are fetched separately with ``getFile``."""

    file_id: str
    file_name: str
    file_size: Optional[int]
    mime_type: Optional[str]


@dataclass(frozen=True)
class Update:
    update_id: int
    kind: str  # "message", "callback" or "other"
    user_id: Optional[int] = None
    chat_id: Optional[int] = None
    chat_type: Optional[str] = None
    date: Optional[int] = None  # message date; None for callbacks
    text: str = ""  # message text, or callback data
    command: Optional[str] = None  # lower-cased "/name" (an "@botname" suffix is dropped); None otherwise
    args: str = ""
    callback_id: Optional[str] = None
    message_id: Optional[int] = None  # the message a callback button sits on
    forwarded: bool = False  # a forwarded message is never a command
    document: Optional[DocumentRef] = None  # an uploaded file; ``text`` is then its caption and ``command`` None
    # Shown to the other members (never logged): ``@username``, else the first and last name; may be empty.
    sender_name: str = ""
    button_label: str = ""  # the label of the pressed inline button, when the callback's message carries it
    # The message a text message replies to (``reply_to_message.message_id``); None when it is no reply.
    reply_to_message_id: Optional[int] = None
    # The chat and message as Telegram sent them. The poller rewrites a member's ``chat_id`` (and a callback's
    # ``message_id``) to the shared conversation; these keep the member's own ids (None: built without them).
    source_chat_id: Optional[int] = None
    source_message_id: Optional[int] = None


@dataclass(frozen=True)
class OutgoingMessage:
    text: str
    reply_markup: Optional[dict] = None
    edit_message_id: Optional[int] = None


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def _chat_type(chat: dict) -> Optional[str]:
    value = chat.get("type")
    if not isinstance(value, str):
        return None
    return value if value in _CHAT_TYPES else "unknown"


def _document(value: Any) -> Optional[DocumentRef]:
    if not isinstance(value, dict) or not isinstance(value.get("file_id"), str) or not value["file_id"]:
        return None
    size = _int(value.get("file_size"))
    mime = value.get("mime_type")
    return DocumentRef(
        file_id=value["file_id"],
        file_name=_text(value.get("file_name"))[:MAX_FILE_NAME],
        file_size=size if size is not None and size >= 0 else None,
        mime_type=mime[:100] if isinstance(mime, str) else None,
    )


def _words(text: str, limit: int) -> str:
    return " ".join(text.split())[:limit].strip()


def _sender_name(sender: Any) -> str:
    sender = _dict(sender)
    username = sender.get("username")
    if isinstance(username, str) and _USERNAME_RE.fullmatch(username):
        return "@" + username
    name = " ".join(part for part in (_text(sender.get("first_name")), _text(sender.get("last_name"))) if part)
    return _words(name, MAX_SENDER_NAME)


def _button_label(markup: Any, data: str) -> str:
    rows = _dict(markup).get("inline_keyboard")
    for row in rows if isinstance(rows, list) else ():
        for button in row if isinstance(row, list) else ():
            if isinstance(button, dict) and button.get("callback_data") == data:
                return _words(_text(button.get("text")), MAX_BUTTON_LABEL)
    return ""


def _split_command(text: str):
    if not text.startswith("/"):
        return None, ""
    match = _COMMAND_RE.match(text)
    if match is None:
        return None, ""
    return "/" + match.group(1).lower(), text[match.end():].strip()


def parse_update(raw: dict) -> Update:
    try:
        return _parse(raw)
    except Exception:  # a hostile payload must never take the poller down
        update_id = _int(raw.get("update_id")) if isinstance(raw, dict) else None
        return Update(update_id=update_id if update_id is not None and update_id >= 0 else -1, kind="other")


def _parse(raw: Any) -> Update:
    raw = _dict(raw)
    update_id = _int(raw.get("update_id"))
    update_id = update_id if update_id is not None and update_id >= 0 else -1

    message = raw.get("message")
    if isinstance(message, dict):
        chat = _dict(message.get("chat"))
        document = _document(message.get("document"))
        # An upload's text is its caption, and a caption is never a command.
        text = _text(message.get("caption")) if document is not None else _text(message.get("text"))
        forwarded = any(key in message for key in _FORWARD_KEYS)
        command, args = (None, "") if forwarded or document is not None else _split_command(text)
        reply_to = message.get("reply_to_message")
        return Update(
            update_id=update_id,
            kind="message",
            user_id=_int(_dict(message.get("from")).get("id")),
            chat_id=_int(chat.get("id")),
            chat_type=_chat_type(chat),
            date=_int(message.get("date")),
            text=text,
            command=command,
            args=args,
            message_id=_int(message.get("message_id")),
            forwarded=forwarded,
            document=document,
            sender_name=_sender_name(message.get("from")),
            reply_to_message_id=_int(reply_to.get("message_id")) if isinstance(reply_to, dict) else None,
            source_chat_id=_int(chat.get("id")),
            source_message_id=_int(message.get("message_id")),
        )

    callback = raw.get("callback_query")
    if isinstance(callback, dict) and isinstance(callback.get("id"), str):
        button_message = _dict(callback.get("message"))
        chat = _dict(button_message.get("chat"))
        return Update(
            update_id=update_id,
            kind="callback",
            user_id=_int(_dict(callback.get("from")).get("id")),
            chat_id=_int(chat.get("id")),
            chat_type=_chat_type(chat),
            text=_text(callback.get("data")),
            callback_id=callback["id"],
            message_id=_int(button_message.get("message_id")),
            sender_name=_sender_name(callback.get("from")),
            button_label=_button_label(button_message.get("reply_markup"), _text(callback.get("data"))),
            source_chat_id=_int(chat.get("id")),
            source_message_id=_int(button_message.get("message_id")),
        )

    return Update(update_id=update_id, kind="other")
