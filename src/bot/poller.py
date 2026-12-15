"""Long-poll loop of the bot: one daemon thread, one update at a time, auth on every update.

Delivery is at-most-once: the update offset is persisted BEFORE anything of an update executes, so a crash or
restart can lose a command (the user resends) but never replay a non-idempotent one such as ``/undo``.
Nothing here logs message text, callback data, a name, a token or a request URL; rejected updates are logged by
id, kind and chat type only.

Several members (``src/bot/auth.py``) share one conversation, keyed by the owner's chat id. An accepted update
from any member is first shown to the other members (what they wrote, the button they pressed, a copy of the
file they sent), then rewritten to the owner's chat id, so every handler sees one chat; the replies go to the
owner's chat id and the fan-out client (``src/bot/fanout.py``) sends them to everyone.
"""
import logging
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, List, Optional, Protocol, Sequence, Set, Tuple

from src.bot.auth import AuthDecision, Authorizer
from src.bot.client import (
    TelegramBotClient,
    TelegramConflict,
    TelegramRetryAfter,
    TelegramUnauthorized,
)
from src.bot.render import chunk_html, esc
from src.bot.state import BotStateStore, Member
from src.bot.updates import OutgoingMessage, Update, parse_update
from src.envfile import merge_env_file

logger = logging.getLogger(__name__)

LONG_POLL_SECONDS = 25
STALE_SECONDS = 900
MAX_BACKOFF_SECONDS = 60
CONFLICT_BACKOFF_SECONDS = 30
ERROR_REPLY = "Something went wrong; nothing was changed unless a diff was shown."
UNNAMED_MEMBER = "A member"
JOINED_NOTICE = "<b>{name}</b> joined. They see everything the bot sends here and can change the profile."


class UnreadableUpdate(Exception):
    """The last update of a batch had no readable id: back off instead of re-fetching it in a tight loop."""


class Router(Protocol):
    def is_mutating(self, update: Update) -> bool: ...

    def handle(self, update: Update) -> List[OutgoingMessage]: ...


class BotPoller:
    def __init__(
        self,
        client: TelegramBotClient,
        state: BotStateStore,
        authorizer: Authorizer,
        router: Router,
        *,
        stop_event: threading.Event,
        env_path: Path,
        on_paired: Callable[[int], None] = lambda chat_id: None,
        on_member_change: Callable[[], None] = lambda: None,
        join_notes: Callable[[], Sequence[str]] = lambda: (),
        commands: Sequence[Tuple[str, str]] = (),
        clock: Callable[[], float] = time.time,
    ):
        # ``client`` may be the fan-out client: replies to the owner's chat reach every member. Echoes and
        # pairing replies go to one chat each, through the plain client underneath.
        self._client = client
        self._direct: Any = getattr(client, "inner", client)
        self._on_member_change = on_member_change
        self._join_notes = join_notes
        self._state = state
        self._authorizer = authorizer
        self._router = router
        self._stop = stop_event
        self._env_path = env_path
        self._on_paired = on_paired
        self._commands = list(commands)
        self._clock = clock

    # --- lifecycle -------------------------------------------------------------------------

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run_forever, name="bot-poller", daemon=True)
        thread.start()
        return thread

    def run_forever(self) -> None:
        if self._commands:  # an empty list would wipe commands registered elsewhere
            try:
                self._client.set_my_commands(self._commands)
            except Exception as exc:  # the menu is a convenience: never stop polling for it
                logger.warning("setMyCommands failed: %s", type(exc).__name__)
        failures = 0
        outage_logged = False
        conflict_logged = False
        while not self._stop.is_set():
            try:
                self.poll_once()
            except TelegramUnauthorized:
                logger.error("bot token rejected; bot polling stopped")
                return
            except TelegramRetryAfter as exc:
                self._stop.wait(exc.retry_after)
            except TelegramConflict:
                if not conflict_logged:
                    conflict_logged = True
                    logger.warning(
                        "another consumer is polling this bot (409); backing off %d s", CONFLICT_BACKOFF_SECONDS
                    )
                self._stop.wait(CONFLICT_BACKOFF_SECONDS)
            except Exception as exc:  # network errors, API errors, a database hiccup: back off and retry
                # One WARNING per outage; repeats stay at DEBUG so a long outage does not flood the log.
                logger.log(
                    logging.DEBUG if outage_logged else logging.WARNING,
                    "bot polling failed: %s",
                    type(exc).__name__,
                )
                outage_logged = True
                self._stop.wait(min(MAX_BACKOFF_SECONDS, 2 ** min(failures, 6)))
                failures += 1
            else:
                failures = 0
                outage_logged = False
                conflict_logged = False

    def poll_once(self) -> int:
        updates = self._client.get_updates(self._state.get_offset(), LONG_POLL_SECONDS)
        handled = 0
        unreadable_last = False
        seen: Set[int] = set()
        for raw in updates:
            if self._stop.is_set():
                break  # not acknowledged: Telegram re-delivers it after the restart
            update_id = parse_update(raw).update_id
            if update_id >= 0 and update_id in seen:
                continue  # an exact repeat inside one batch never runs a command twice
            seen.add(update_id)
            unreadable_last = update_id < 0
            self.process(raw)
            handled += 1
        if unreadable_last:
            # Nothing later in the batch moved the offset past it, so Telegram would hand it out again at once.
            raise UnreadableUpdate("update without a readable id")
        return handled

    # --- one update ------------------------------------------------------------------------

    def process(self, update_raw: dict) -> None:
        update = parse_update(update_raw)
        if update.update_id >= 0:
            # Stored as given, even below the saved offset: Telegram can continue with lower ids after a long idle.
            self._state.set_offset(update.update_id + 1)  # before anything executes: at-most-once
        decision = self._authorizer.decide(update)
        if decision is AuthDecision.REJECT:
            logger.info("rejected update %d (%s, %s)", update.update_id, update.kind, update.chat_type)
            return
        if decision is AuthDecision.PAIRING_ATTEMPT:
            self._pair(update)
            return
        self._handle_accepted(update)

    def _pair(self, update: Update) -> None:
        outcome = self._authorizer.try_pair(update)
        if outcome.paired and not outcome.added_member:  # the owner: the alert chat and a fresh conversation
            try:
                merge_env_file(self._env_path, {"TELEGRAM_CHAT_ID": str(update.chat_id)})
            except OSError as exc:  # pairing stays; only the notifier's .env copy is missing
                logger.warning("could not write TELEGRAM_CHAT_ID to .env: %s", type(exc).__name__)
            self._on_paired(update.chat_id)
        if outcome.added_member:
            self._member_joined(update, outcome.reply)
        elif outcome.reply:
            self._send(update.chat_id, [OutgoingMessage(outcome.reply)], direct=True)

    def _member_joined(self, update: Update, reply: Optional[str]) -> None:
        """A further member: no ``.env`` change and no reset; the others are told, the fan-out refreshed."""
        members = self._state.list_members()
        logger.info("member added (now %d members)", len(members))
        try:
            self._on_member_change()
        except Exception as exc:
            logger.warning("member change hook failed: %s", type(exc).__name__)
        notes = [OutgoingMessage(reply)] if reply else []
        try:
            notes.extend(OutgoingMessage(note) for note in self._join_notes())
        except Exception as exc:
            logger.warning("join notes failed: %s", type(exc).__name__)
        self._send(update.chat_id, notes, direct=True)
        notice = [OutgoingMessage(JOINED_NOTICE.format(name=esc(update.sender_name or UNNAMED_MEMBER)))]
        for member in members:
            if member.user_id != update.user_id:
                self._send(member.chat_id, notice, direct=True)

    def _answer(self, update: Update) -> None:
        try:  # a stale button ("query is too old") must not drop the press
            self._client.answer_callback_query(update.callback_id)
        except Exception as exc:
            logger.debug("answerCallbackQuery failed: %s", type(exc).__name__)

    def _handle_accepted(self, update: Update) -> None:
        is_press = update.kind == "callback" and bool(update.callback_id)
        answers = getattr(self._router, "answers_callback", None)
        # Feedback buttons answer with a toast of what was saved, so their handler answers the press itself.
        self_answer = is_press and answers is not None and bool(answers(update))
        if is_press and not self_answer:
            self._answer(update)
        personal = getattr(self._router, "personal_callback", None)
        quiet = is_press and personal is not None and bool(personal(update))
        try:
            update = self._share(update, echo=not quiet)
        except Exception as exc:  # unknown members: never run it under a member's own chat (a second conversation)
            logger.error("reading the members failed on update %d: %s", update.update_id, type(exc).__name__)
            if self_answer:
                self._answer(update)
            self._send(update.chat_id, [OutgoingMessage(ERROR_REPLY)], direct=True)
            return
        try:
            if (
                self._router.is_mutating(update)
                and update.date
                and self._clock() - update.date > STALE_SECONDS
            ):
                messages = [
                    OutgoingMessage(
                        f"Ignored {update.command}: it was sent more than 15 minutes ago. "
                        "Send it again if you still want it."
                    )
                ]
            else:
                messages = self._router.handle(update)
        except Exception as exc:  # never include the message: it can hold user text
            logger.error("handler failed on update %d: %s", update.update_id, type(exc).__name__)
            if self_answer:  # the handler may not have reached its own answer
                self._answer(update)
            messages = [OutgoingMessage(ERROR_REPLY)]
        self._send(update.chat_id, messages)

    # --- several members ------------------------------------------------------------------------

    def _share(self, update: Update, echo: bool = True) -> Update:
        """Store a changed member name, show the update to the other members, then key it to the owner's chat.

        Only reading the members may raise; the name and the echo are courtesies whose failures are logged.
        ``echo=False``: a press that concerns the presser only (a 👍 / 👎 rating) is not shown to the others."""
        members = self._state.list_members()
        sender = next((m for m in members if m.user_id == update.user_id), None)
        if sender is None:
            return update
        if update.sender_name and update.sender_name != sender.name:
            try:
                self._state.set_member_name(sender.user_id, update.sender_name)
            except Exception as exc:
                logger.warning("storing a member name failed: %s", type(exc).__name__)
        others = [m for m in members if m.user_id != sender.user_id]
        if not others:
            return update
        try:
            if echo:
                self._echo(update, others)
        except Exception as exc:
            logger.warning("showing update %d to the other members failed: %s", update.update_id, type(exc).__name__)
        owner = members[0]
        if update.chat_id == owner.chat_id:
            return update
        message_id = None
        if update.kind == "callback":
            resolve = getattr(self._client, "resolve", None)
            message_id = resolve(update.chat_id, update.message_id) if resolve is not None else None
        return replace(update, chat_id=owner.chat_id, message_id=message_id)

    def _echo(self, update: Update, others: Sequence[Member]) -> None:
        name = f"<b>{esc(update.sender_name or UNNAMED_MEMBER)}</b>"
        copy = False
        if update.kind == "callback":
            label = f"“{esc(update.button_label)}”" if update.button_label else "a button"
            text = f"{name} pressed {label}"
        elif update.document is not None:
            text, copy = f"{name} sent this file:", True
        elif not update.text:
            text, copy = f"{name} sent this:", True
        else:
            text = f"{name} wrote:\n{esc(update.text)}"
        for member in others:
            self._send(member.chat_id, [OutgoingMessage(text)], direct=True)
            if copy and update.message_id is not None and update.chat_id is not None:
                self._direct.copy_message(member.chat_id, update.chat_id, update.message_id)

    def _send(self, chat_id: int, messages: Sequence[OutgoingMessage], *, direct: bool = False) -> None:
        client = self._direct if direct else self._client
        for message in messages:
            pieces = chunk_html(message.text)
            if not pieces:
                continue
            last = len(pieces) - 1
            for index, piece in enumerate(pieces):
                markup = message.reply_markup if index == last else None
                if index == 0 and message.edit_message_id is not None:
                    client.edit_message_text(chat_id, message.edit_message_id, piece, markup)
                else:
                    client.send_message(chat_id, piece, markup)
