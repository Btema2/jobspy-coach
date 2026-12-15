"""In-memory Telegram Bot API for tests: an ``httpx.MockTransport`` that records every request."""
import json
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx


def _confirmed(update: dict, offset: int) -> bool:
    uid = update.get("update_id")
    return isinstance(uid, int) and not isinstance(uid, bool) and uid < offset


class FakeTelegram:
    def __init__(self) -> None:
        self.requests: List[Tuple[str, dict]] = []
        self._queue: List[List[dict]] = []
        self._unfiltered: set = set()
        self._overrides: Dict[str, List[Tuple[int, Any]]] = {}
        self._next_message_id = 100
        self.sent_ids: List[int] = []  # the id answered to each ``sendMessage`` (not overridden), in order
        self._files: Dict[str, Tuple[str, bytes]] = {}  # file_id -> (file_path, content)
        self.transport = httpx.MockTransport(self._handle)

    def queue_updates(self, batch: List[dict], *, ignore_offset: bool = False) -> None:
        """The next ``getUpdates`` call returns ``batch``.

        Like the real API, a batch stays pending until a later call confirms it with a higher ``offset``
        (updates with an id below ``offset`` are dropped); a poller that restarts with the saved offset
        therefore sees only what it never acknowledged. ``ignore_offset=True`` hands the batch out once
        whatever the offset is (the server picked ids lower than the saved offset, for example after a long idle).
        """
        self._queue.append(list(batch))
        if ignore_offset:
            self._unfiltered.add(id(self._queue[-1]))

    def _updates_for(self, offset: Optional[int]) -> List[dict]:
        if offset is not None:
            for group in self._queue:
                if id(group) in self._unfiltered:
                    continue
                group[:] = [u for u in group if not _confirmed(u, offset)]
            self._queue[:] = [g for g in self._queue if g]
        if not self._queue:
            return []
        group = self._queue[0]
        self._unfiltered.discard(id(group))  # an unfiltered batch is handed out once, then confirmed normally
        return list(group)

    def respond(self, method: str, status: int, body: Any) -> None:
        """The next call of ``method`` answers with this status and JSON body (FIFO per method)."""
        self._overrides.setdefault(method, []).append((status, body))

    def serve_file(self, file_id: str, file_path: str, content: bytes) -> None:
        """``getFile`` answers for ``file_id`` with ``file_path``; ``GET /file/bot<token>/<file_path>`` serves ``content``."""
        self._files[file_id] = (file_path, content)

    def calls(self, method: str) -> List[dict]:
        return [body for name, body in self.requests if name == method]

    def _handle_download(self, request: httpx.Request) -> httpx.Response:
        # /file/bot<token>/<file_path>: routed by the path (a file path has slashes), recorded without the token
        path = request.url.path.split("/file/bot", 1)[1].split("/", 1)[1]
        self.requests.append(("download", {"file_path": path}))
        for file_path, content in self._files.values():
            if file_path == path:
                return httpx.Response(200, content=content)
        return httpx.Response(404, json={"ok": False, "error_code": 404, "description": "Not Found"})

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.startswith("/file/bot"):
            return self._handle_download(request)
        method = request.url.path.rsplit("/", 1)[-1]
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        self.requests.append((method, body))
        pending = self._overrides.get(method)
        if pending:
            status, payload = pending.pop(0)
            return httpx.Response(status, json=payload)
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": self._updates_for(body.get("offset"))})
        if method == "sendMessage":
            self._next_message_id += 1
            self.sent_ids.append(self._next_message_id)
            return httpx.Response(200, json={"ok": True, "result": {"message_id": self._next_message_id}})
        if method == "getFile":
            entry = self._files.get(body.get("file_id"))
            if entry is None:
                return httpx.Response(
                    400, json={"ok": False, "error_code": 400, "description": "Bad Request: wrong file_id"}
                )
            result = {"file_id": body["file_id"], "file_path": entry[0], "file_size": len(entry[1])}
            return httpx.Response(200, json={"ok": True, "result": result})
        if method == "copyMessage":
            self._next_message_id += 1
            return httpx.Response(200, json={"ok": True, "result": {"message_id": self._next_message_id}})
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 1, "is_bot": True, "username": "fake_bot"}})
        return httpx.Response(200, json={"ok": True, "result": True})


def message_update(
    update_id: int,
    text: str,
    *,
    user_id: int = 111,
    chat_id: int = 111,
    chat_type: str = "private",
    date: Optional[int] = None,
    username: Optional[str] = None,
    reply_to: Optional[int] = None,
) -> dict:
    """A text message; ``reply_to`` makes it a reply to that message id (of the bot, in the same chat)."""
    sender: Dict[str, Any] = {"id": user_id, "is_bot": False, "first_name": "<NAME>"}
    if username is not None:
        sender["username"] = username
    message: Dict[str, Any] = {
        "message_id": update_id,
        "date": int(time.time()) if date is None else date,
        "from": sender,
        "chat": {"id": chat_id, "type": chat_type},
        "text": text,
    }
    if reply_to is not None:
        message["reply_to_message"] = {
            "message_id": reply_to,
            "date": int(time.time()),
            "from": {"id": 1, "is_bot": True, "first_name": "<BOT>"},
            "chat": {"id": chat_id, "type": chat_type},
            "text": "<EARLIER BOT MESSAGE>",
        }
    return {"update_id": update_id, "message": message}


def callback_update(
    update_id: int,
    data: str,
    *,
    user_id: int = 111,
    chat_id: int = 111,
    chat_type: str = "private",
    message_id: int = 5,
    username: Optional[str] = None,
    reply_markup: Optional[dict] = None,
) -> dict:
    sender: Dict[str, Any] = {"id": user_id, "is_bot": False, "first_name": "<NAME>"}
    if username is not None:
        sender["username"] = username
    button_message: Dict[str, Any] = {
        "message_id": message_id,
        "date": int(time.time()),
        "chat": {"id": chat_id, "type": chat_type},
    }
    if reply_markup is not None:
        button_message["reply_markup"] = reply_markup
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "from": sender,
            "data": data,
            "message": button_message,
        },
    }


def document_update(
    update_id: int,
    file_id: str,
    file_name: str,
    *,
    caption: Optional[str] = None,
    file_size: Optional[int] = None,
    mime_type: Optional[str] = "text/plain",
    user_id: int = 111,
    chat_id: int = 111,
    chat_type: str = "private",
    date: Optional[int] = None,
) -> dict:
    update = message_update(update_id, "", user_id=user_id, chat_id=chat_id, chat_type=chat_type, date=date)
    message = update["message"]
    del message["text"]
    document: Dict[str, Any] = {"file_id": file_id, "file_unique_id": "u" + file_id, "file_name": file_name}
    if file_size is not None:
        document["file_size"] = file_size
    if mime_type is not None:
        document["mime_type"] = mime_type
    message["document"] = document
    if caption is not None:
        message["caption"] = caption
    return update
