"""Pairing and per-update authorisation (security-critical: every update passes ``Authorizer.decide``).

A member is identified by user id AND chat id AND a private chat; nothing else is ever accepted. The first
pairing is the owner (``bot_state.paired_*``); up to ``MAX_MEMBERS`` people in all share the profile and the
conversation, each joining with their own code (``issue_invite``, the bot's ``/invite`` or the CLI's
``bot invite``). Codes are single-use, expire after 15 minutes and are stored only as a hash; five wrong codes
lock pairing in memory until the process restarts or a member asks for a new code. While paired, a stranger's
``/start <code>`` is only looked at while a code is pending; otherwise it is dropped like any other stranger's
update. Nothing here logs a code, a code attempt, a name or message text.
"""
import enum
import hashlib
import hmac
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Callable, Optional

from src.bot.state import BotStateStore
from src.bot.updates import Update

logger = logging.getLogger(__name__)

CODE_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"  # Crockford base32: 8 characters are 40 bits
CODE_LENGTH = 8
PAIRING_TTL_SECONDS = 900
MAX_PAIRING_ATTEMPTS = 5
MAX_MEMBERS = 5  # the owner included

_POSITIVE_INT_RE = re.compile(r"[0-9]+")


def generate_pairing_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))


def normalise_code(text: str) -> str:
    """Upper-case, drop spaces and dashes, map the look-alikes O -> 0 and I, L -> 1."""
    cleaned = text.upper().replace(" ", "").replace("-", "")
    return cleaned.replace("O", "0").replace("I", "1").replace("L", "1")


def format_code(code: str) -> str:
    return f"{code[:4]}-{code[4:]}"


def hash_code(code: str) -> str:
    return hashlib.sha256(normalise_code(code).encode("utf-8")).hexdigest()


def issue_pairing_code(state: BotStateStore, now: float) -> str:
    """Store the hash of a fresh code (valid for 15 minutes) and return the plain code, once."""
    code = generate_pairing_code()
    state.set_pairing_code(hash_code(code), now + PAIRING_TTL_SECONDS)
    return code


def adopt_chat_id(state: BotStateStore, raw: Optional[str]) -> bool:
    """Adopt ``TELEGRAM_CHAT_ID`` as the paired chat when unpaired and it is a positive integer.

    The local ``.env`` is the trust anchor; a private chat id equals the user id, so both are that number.
    """
    if state.get_pairing() is not None or raw is None:
        return False
    text = raw.strip()
    if not _POSITIVE_INT_RE.fullmatch(text) or int(text) <= 0:
        return False
    state.set_pairing(int(text), int(text))
    return True


class NotPaired(Exception):
    """An invite needs an existing pairing (the first person pairs with ``jobspy-coach init``)."""


class MemberLimitReached(Exception):
    """``MAX_MEMBERS`` people are paired already."""


def member_joined_reply(others: int) -> str:
    plural = "" if others == 1 else "s"
    return (
        f"Paired. You share this bot's profile with {others} other member{plural}: what you send here and what "
        "the bot answers is shown to everyone. Send /help to see the commands."
    )


class AuthDecision(enum.Enum):
    ACCEPT = "accept"
    PAIRING_ATTEMPT = "pairing_attempt"
    REJECT = "reject"


@dataclass(frozen=True)
class PairOutcome:
    paired: bool
    reply: Optional[str]
    added_member: bool = False  # True: a further member joined (the owner and the conversation are unchanged)


class Authorizer:
    def __init__(self, state: BotStateStore, *, clock: Callable[[], float] = time.time):
        self._state = state
        self._clock = clock
        self._locked = False
        state.reset_attempts()  # "locked until restart": a new process starts with a clean counter

    @property
    def pairing_locked(self) -> bool:
        return self._locked

    def issue_invite(self) -> str:
        """A fresh code for one more member (a member asked for it): lifts the lock, 5 new guesses."""
        if self._state.get_pairing() is None:
            raise NotPaired()
        if len(self._state.list_members()) >= MAX_MEMBERS:
            raise MemberLimitReached()
        self._locked = False
        return issue_pairing_code(self._state, self._clock())  # also resets the attempt counter

    def decide(self, update: Update) -> AuthDecision:
        if update.kind == "other" or update.user_id is None or update.chat_id is None:
            return AuthDecision.REJECT
        if update.forwarded:  # a forwarded "/undo" carries the forward time: never a command, never pairing
            return AuthDecision.REJECT
        is_start = (
            update.kind == "message"
            and update.chat_type == "private"
            and update.command == "/start"
            and bool(update.args)
            and not self._locked
        )
        members = self._state.list_members()
        if members:
            if update.chat_type == "private" and any(
                m.user_id == update.user_id and m.chat_id == update.chat_id for m in members
            ):
                return AuthDecision.ACCEPT
            joining = (
                is_start
                and len(members) < MAX_MEMBERS
                and not any(m.user_id == update.user_id for m in members)
                and self._state.get_pairing_code() is not None
            )
            return AuthDecision.PAIRING_ATTEMPT if joining else AuthDecision.REJECT
        return AuthDecision.PAIRING_ATTEMPT if is_start else AuthDecision.REJECT

    def try_pair(self, update: Update) -> PairOutcome:
        code = self._state.get_pairing_code()
        if code is None:
            return PairOutcome(False, None)
        if self._clock() > code.expires_at:
            self._state.clear_pairing_code()
            return PairOutcome(False, None)
        if update.user_id is None or update.chat_id is None:
            return PairOutcome(False, None)
        if hmac.compare_digest(hash_code(update.args), code.code_hash):
            name = update.sender_name or None
            members = self._state.list_members()
            if not members:
                self._state.set_pairing(update.user_id, update.chat_id)
                if name:
                    self._state.set_member_name(update.user_id, name)
                return PairOutcome(True, "Paired. Send /help to see the commands.")
            if len(members) >= MAX_MEMBERS or not self._state.add_member(update.user_id, update.chat_id, name):
                return PairOutcome(False, None)
            return PairOutcome(True, member_joined_reply(len(members)), added_member=True)
        attempts = self._state.record_failed_attempt()
        if attempts >= MAX_PAIRING_ATTEMPTS:
            self._locked = True
            logger.warning(
                "pairing locked after %d wrong codes; restart the daemon to try again", MAX_PAIRING_ATTEMPTS
            )
            return PairOutcome(False, None)
        return PairOutcome(False, "Pairing code not accepted.")
