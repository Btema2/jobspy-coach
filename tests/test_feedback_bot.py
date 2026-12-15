"""Per-job feedback end to end: fake Telegram and fake LLM transports, the real poller, router, worker and stores.

Alerts and digests are recorded in ``sent_messages`` as the notifier would (message ids 7001+ so they never collide
with the fake Telegram's own ids, which start at 101). Placeholders only; no network, no real .env.
"""
import json
import logging
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional

import httpx
import pytest

import src.bot.conversation as conv
from src.bot.auth import Authorizer
from src.bot.chat_llm import ChatLLM
from src.bot.client import TelegramBotClient
from src.bot.commands import COMMANDS, TRIGGER_STARTED, BotContext, CommandRouter
from src.bot.conversation_store import ConversationStore, PendingChange
from src.bot.fanout import FanoutClient
from src.bot.feedback import ASK_VERDICT_REPLY, WHICH_ONE_REPLY, parse_item_number, verdict_from_words
from src.bot.poller import BotPoller
from src.bot.privacy import CONSENT_VERSION
from src.bot.state import BotStateStore
from src.config import Settings
from src.profile.ops import create_starter_profile
from src.profile.store import ProfileStore
from src.storage.db import Database
from src.storage.feedback import ASK_COOLDOWN_DAYS, DAY_SECONDS, FeedbackStore
from src.storage.models import JobPosting
from tests.fake_llm import ScriptedLLM, make_providers, nim_reply
from tests.fake_telegram import FakeTelegram, callback_update, message_update

TOKEN = "123456:FEEDBACK-TOKEN-PLACEHOLDER"
USER, MEMBER, STRANGER = 111, 222, 333
WOW_MSG, DIGEST_MSG, MEMBER_WOW_MSG, OTHER_MSG = 7001, 7002, 8001, 7999
EMAIL = "first.last@example.org"


class PacedTelegram:
    def __init__(self) -> None:
        self.fake = FakeTelegram()
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        response = self.fake._handle(request)
        if request.url.path.endswith("/getUpdates") and response.json()["result"] == []:
            time.sleep(0.02)
        return response

    def texts(self) -> List[str]:
        return [c["text"] for c in self.fake.calls("sendMessage")]

    def toasts(self) -> List[Optional[str]]:
        return [c.get("text") for c in self.fake.calls("answerCallbackQuery")]

    def edits(self) -> List[dict]:
        return self.fake.calls("editMessageReplyMarkup")


def wait_for(predicate: Callable[[], bool], timeout: float = 8.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def labels(markup: dict) -> List[List[str]]:
    return [[b["text"] for b in row] for row in markup["inline_keyboard"]]


def data(markup: dict) -> List[str]:
    return [b.get("callback_data") or b.get("url") for row in markup["inline_keyboard"] for b in row]


class Harness:
    def __init__(self, tmp_path: Path, *, nim: Optional[ScriptedLLM] = None, consent: bool = True,
                 member: bool = False, jobs: int = 3) -> None:
        self.tmp_path = tmp_path
        self.stop = threading.Event()
        self.telegram = PacedTelegram()
        self.db_path = tmp_path / "fb.db"
        self.db = Database(self.db_path)
        self.db.init_db()
        self.store = ProfileStore(self.db)
        create_starter_profile(self.store, wow_threshold=8.5, digest_threshold=6.5, output_language="en")
        BotStateStore(self.db).set_pairing(USER, USER)
        self.member = member
        if member:
            BotStateStore(self.db).set_member_name(USER, "@owner_1")
            BotStateStore(self.db).add_member(MEMBER, MEMBER, "@member_2")
        if consent:
            ConversationStore(self.db).record_consent(USER, CONSENT_VERSION)
        self.feedback = FeedbackStore(self.db)
        self.jobs = [self.add_job(n) for n in range(1, jobs + 1)]
        now = time.time()
        self.feedback.record_sent(USER, WOW_MSG, [(1, self.jobs[0])], "wow", now)
        self.feedback.record_sent(USER, DIGEST_MSG, [(1, self.jobs[1]), (2, self.jobs[2])], "digest", now)
        if member:
            self.feedback.record_sent(MEMBER, MEMBER_WOW_MSG, [(1, self.jobs[0])], "wow", now)
        self.offset = 0.0  # added to the feedback clock (the 7-day guard)
        self.nim = nim
        self.threads: List[threading.Thread] = []
        self.build()

    def add_job(self, n: int) -> int:
        return self.db.save_job(JobPosting(
            dedup_hash=f"fbjob{n}", site="indeed", job_url=f"https://example.test/job/{n}", title=f"<TITLE {n}>",
            company=f"<CO {n}>", location="<LOCATION>", description="d" * 200,
        ))[0]

    def build(self) -> None:
        """A fresh router, poller and worker over the same database (a daemon restart builds exactly this)."""
        chat_llm = None
        if self.nim is not None:
            providers = make_providers(self.nim.transport, None, stop_event=self.stop)
            chat_llm = ChatLLM(lambda: providers, stop_event=self.stop)
        ctx = BotContext(
            db_path=self.db_path, env_path=self.tmp_path / ".env", settings=Settings(_env_file=None),
            trigger_cycle=lambda notify=False: TRIGGER_STARTED, is_cycle_running=lambda: False, scraper=None,
            stop_event=self.stop, chat_llm=chat_llm, clock=lambda: time.time() + self.offset,
        )
        client = TelegramBotClient(TOKEN, transport=self.telegram.transport, stop_event=self.stop)
        if self.member:
            client = FanoutClient(client)
            client.set_members(USER, [MEMBER])
        self.router = CommandRouter(ctx, client=client)
        state = BotStateStore(Database(self.db_path))
        self.poller = BotPoller(client, state, Authorizer(state), self.router, stop_event=self.stop,
                                env_path=self.tmp_path / ".env", commands=COMMANDS)

    def start(self) -> "Harness":
        thread = threading.Thread(target=self.poller.run_forever, name="fb-poller", daemon=True)
        thread.start()
        self.threads = [thread, self.router.conversation.start()]
        return self

    def finish(self) -> None:
        self.stop.set()
        for thread in self.threads:
            thread.join(timeout=2)
        assert not any(t.is_alive() for t in self.threads)

    def restart(self) -> None:
        self.finish()
        self.stop = threading.Event()
        self.build()
        self.start()

    def send(self, *updates: dict) -> None:
        self.telegram.fake.queue_updates(list(updates))

    def wait_toasts(self, count: int) -> List[Optional[str]]:
        assert wait_for(lambda: len(self.telegram.toasts()) >= count), self.telegram.toasts()
        return self.telegram.toasts()

    def wait_text(self, predicate: Callable[[str], bool]) -> str:
        assert wait_for(lambda: any(predicate(t) for t in self.telegram.texts())), self.telegram.texts()
        return next(t for t in self.telegram.texts() if predicate(t))

    def version(self) -> int:
        return self.store.read_snapshot().version


_ids = iter(range(1, 10_000))


def uid() -> int:
    return next(_ids)


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(conv, "DEBOUNCE_SECONDS", 0.1)


@pytest.fixture
def quiet_httpx():
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    levels = [lg.level for lg in loggers]
    for lg in loggers:
        lg.setLevel(logging.WARNING)
    yield
    for lg, level in zip(loggers, levels):
        lg.setLevel(level)


def press(h: Harness, data_: str, *, user: int = USER, chat: int = USER, message: int = WOW_MSG) -> dict:
    return callback_update(uid(), data_, user_id=user, chat_id=chat, message_id=message)


def reply(text: str, to: int, *, user: int = USER, chat: int = USER) -> dict:
    return message_update(uid(), text, user_id=user, chat_id=chat, reply_to=to)


# --- pure helpers ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("text,expected", [
    ("#2 not for me", (2, "not for me")), ("2. not for me", (2, "not for me")), ("2) meh", (2, "meh")),
    ("2", (2, "")), ("# 3 great", (3, "great")), ("2.5 years asked", (None, "2.5 years asked")),
    ("10k salary", (None, "10k salary")), ("not coding", (None, "not coding")),
])
def test_parse_item_number(text, expected):
    assert parse_item_number(text) == expected


@pytest.mark.parametrize("text,expected", [
    ("that's trash", "down"), ("not coding", "down"), ("great, more like it", "up"), ("👍", "up"), ("👎", "down"),
    ("hmm", None), ("good but no", None),
])
def test_verdict_from_words(text, expected):
    assert verdict_from_words(text) == expected


# --- buttons ----------------------------------------------------------------------------------------------


def test_thumbs_up_saves_toasts_and_marks_the_wow_button(tmp_path):
    h = Harness(tmp_path).start()
    try:
        job = h.jobs[0]
        h.send(press(h, f"fb:{job}:up"))
        assert h.wait_toasts(1) == ["Saved 👍"]
        assert wait_for(lambda: len(h.telegram.edits()) == 1)
        edit = h.telegram.edits()[0]
        assert (edit["chat_id"], edit["message_id"]) == (USER, WOW_MSG)
        assert edit["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://example.test/job/1"
        assert labels(edit["reply_markup"])[1] == ["👍 ✓", "👎"]
        assert h.feedback.get(job, USER).verdict == "up"

        h.send(press(h, f"fb:{job}:up"))  # the same press again: answered, nothing changes, no edit
        assert h.wait_toasts(2)[-1] == "Saved 👍"
        time.sleep(0.1)
        assert len(h.telegram.edits()) == 1
        assert h.telegram.texts() == []  # buttons answer with toasts only
    finally:
        h.finish()


def test_thumbs_down_offers_reasons_then_shows_the_reason(tmp_path):
    h = Harness(tmp_path).start()
    try:
        job = h.jobs[0]
        h.send(press(h, f"fb:{job}:down"))
        assert h.wait_toasts(1) == ["Saved 👎"]
        assert wait_for(lambda: len(h.telegram.edits()) == 1)
        offered = h.telegram.edits()[0]["reply_markup"]
        assert labels(offered)[1:] == [["Wrong role", "Location"], ["Language", "Seniority"],
                                       ["Requirements too far", "Other (reply with why)"]]
        assert f"fr:{job}:location" in data(offered)

        h.send(press(h, f"fr:{job}:location"))
        assert h.wait_toasts(2)[-1] == "Saved 👎 · Location"
        assert wait_for(lambda: len(h.telegram.edits()) == 2)
        assert labels(h.telegram.edits()[1]["reply_markup"])[1] == ["👍", "👎 · Location ✓"]
        saved = h.feedback.get(job, USER)
        assert (saved.verdict, saved.reason_code) == ("down", "location")

        h.send(press(h, f"fr:{job}:location"))  # late or repeated: idempotent
        h.send(press(h, f"fb:{job}:up"))  # a new verdict replaces the old one (and its reason)
        assert h.wait_toasts(4)[-2:] == ["Saved 👎 · Location", "Saved 👍"]
        assert wait_for(lambda: h.feedback.get(job, USER).verdict == "up")
        assert h.feedback.get(job, USER).reason_code is None
        with h.db._get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM job_feedback").fetchone()[0] == 1
    finally:
        h.finish()


def test_digest_buttons_edit_only_their_own_item_row(tmp_path):
    h = Harness(tmp_path).start()
    try:
        second = h.jobs[2]
        h.send(press(h, f"fb:{second}:down", message=DIGEST_MSG))
        assert wait_for(lambda: len(h.telegram.edits()) == 1)
        rows = labels(h.telegram.edits()[0]["reply_markup"])
        assert rows[0] == ["#1 👍", "#1 👎"]
        assert rows[1:] == [["#2 Wrong role", "#2 Location"], ["#2 Language", "#2 Seniority"],
                            ["#2 Requirements too far", "#2 Other (reply with why)"]]
        h.send(press(h, f"fr:{second}:seniority", message=DIGEST_MSG))
        assert wait_for(lambda: len(h.telegram.edits()) == 2)
        assert labels(h.telegram.edits()[1]["reply_markup"]) == [["#1 👍", "#1 👎"], ["#2 👍", "#2 👎 · Seniority ✓"]]
    finally:
        h.finish()


def test_a_stranger_press_is_dropped_without_an_answer(tmp_path):
    h = Harness(tmp_path).start()
    try:
        h.send(press(h, f"fb:{h.jobs[0]}:down", user=STRANGER, chat=STRANGER))
        h.send(message_update(uid(), "/help"))  # a later update proves the first one was processed
        assert wait_for(lambda: len(h.telegram.texts()) == 1)
        assert h.telegram.toasts() == [] and h.telegram.edits() == []
        assert h.feedback.get(h.jobs[0], STRANGER) is None
    finally:
        h.finish()


def test_a_members_press_on_their_copy_is_theirs_and_not_echoed(tmp_path):
    h = Harness(tmp_path, member=True).start()
    try:
        job = h.jobs[0]
        h.send(press(h, f"fb:{job}:down", user=MEMBER, chat=MEMBER, message=MEMBER_WOW_MSG))
        assert h.wait_toasts(1) == ["Saved 👎"]
        assert wait_for(lambda: len(h.telegram.edits()) == 1)
        edit = h.telegram.edits()[0]
        assert (edit["chat_id"], edit["message_id"]) == (MEMBER, MEMBER_WOW_MSG)  # their copy only
        assert h.feedback.get(job, MEMBER).verdict == "down" and h.feedback.get(job, USER) is None

        h.send(press(h, f"fb:{job}:up"))  # the owner rates the same job on their own copy
        assert h.wait_toasts(2)[-1] == "Saved 👍"
        assert wait_for(lambda: len(h.telegram.edits()) == 2)
        assert (h.telegram.edits()[1]["chat_id"], h.telegram.edits()[1]["message_id"]) == (USER, WOW_MSG)
        assert h.feedback.get(job, MEMBER).verdict == "down"
        assert not any("pressed" in t for t in h.telegram.texts())  # ratings are not echoed to the others
    finally:
        h.finish()


def test_buttons_work_after_a_restart(tmp_path):
    h = Harness(tmp_path, member=True).start()
    try:
        h.restart()  # a new fan-out client knows no copies; the job id is in the callback
        job = h.jobs[0]
        h.send(press(h, f"fb:{job}:down", user=MEMBER, chat=MEMBER, message=MEMBER_WOW_MSG))
        h.send(press(h, f"fr:{job}:language", user=MEMBER, chat=MEMBER, message=MEMBER_WOW_MSG))
        assert h.wait_toasts(2) == ["Saved 👎", "Saved 👎 · Language"]
        assert wait_for(lambda: h.feedback.get(job, MEMBER).reason_code == "language")
        assert wait_for(lambda: len(h.telegram.edits()) == 2)
        assert labels(h.telegram.edits()[1]["reply_markup"])[1] == ["👍", "👎 · Language ✓"]
    finally:
        h.finish()


def test_a_job_that_is_gone_and_malformed_data_get_a_toast(tmp_path):
    h = Harness(tmp_path).start()
    try:
        h.send(press(h, "fb:987654:up"), press(h, "fb:abc:up"), press(h, f"fr:{h.jobs[0]}:salary"))
        assert h.wait_toasts(3) == ["This job is no longer stored.", "This button is no longer active.",
                                    "This button is no longer active."]
        assert h.telegram.edits() == []
    finally:
        h.finish()


# --- replies without a model --------------------------------------------------------------------------------


def test_a_reply_to_a_wow_alert_without_a_model(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    h = Harness(tmp_path).start()
    try:
        h.send(reply(f"trash, not coding at all, write to {EMAIL}", WOW_MSG))
        text = h.wait_text(lambda t: t.startswith("Noted"))
        assert text == "Noted: 👎 — “trash, not coding at all, write to [email]”."
        saved = h.feedback.get(h.jobs[0], USER)
        assert saved.verdict == "down" and EMAIL not in saved.note and "[email]" in saved.note
        assert wait_for(lambda: len(h.telegram.edits()) == 1)  # no reason given: the reasons are offered
        assert "Wrong role" in labels(h.telegram.edits()[0]["reply_markup"])[1]
        assert "not coding" not in caplog.text and EMAIL not in caplog.text
    finally:
        h.finish()


def test_a_reply_to_digest_item_two(tmp_path):
    h = Harness(tmp_path).start()
    try:
        h.send(reply("#2 great, more like this", DIGEST_MSG))
        assert h.wait_text(lambda t: t.startswith("Noted")) == "Noted #2: 👍 — “great, more like this”."
        assert h.feedback.get(h.jobs[2], USER).verdict == "up"
        assert h.feedback.get(h.jobs[1], USER) is None
        assert wait_for(lambda: len(h.telegram.edits()) == 1)
        assert labels(h.telegram.edits()[0]["reply_markup"]) == [["#1 👍", "#1 👎"], ["#2 👍 ✓", "#2 👎"]]
    finally:
        h.finish()


def test_a_reply_to_a_digest_without_a_number_asks_which_one(tmp_path):
    h = Harness(tmp_path).start()
    try:
        h.send(reply("not for me", DIGEST_MSG))
        h.wait_text(lambda t: t == WHICH_ONE_REPLY)
        assert h.feedback.get(h.jobs[1], USER) is None
        h.send(message_update(uid(), "1"))
        assert h.wait_text(lambda t: t.startswith("Noted")) == "Noted #1: 👎 — “not for me”."
        assert h.feedback.get(h.jobs[1], USER).verdict == "down"

        h.send(reply("bad", DIGEST_MSG))  # one round only: anything but a number drops the question
        h.wait_text(lambda t: t == WHICH_ONE_REPLY and h.telegram.texts().count(WHICH_ONE_REPLY) == 2)
        h.send(message_update(uid(), "/help"))
        assert wait_for(lambda: any("/feedback" in t for t in h.telegram.texts()))
        h.send(message_update(uid(), "2"))
        time.sleep(0.2)
        assert h.feedback.get(h.jobs[2], USER) is None
    finally:
        h.finish()


def test_a_reply_to_another_bot_message_behaves_as_before(tmp_path):
    h = Harness(tmp_path).start()
    try:
        h.send(message_update(uid(), "add a role please"))
        assert wait_for(lambda: len(h.telegram.texts()) == 1)
        plain = h.telegram.texts()[0]
        h.send(reply("add a role please", OTHER_MSG))
        assert wait_for(lambda: len(h.telegram.texts()) == 2)
        assert h.telegram.texts()[1] == plain
        with h.db._get_connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM job_feedback").fetchone()[0] == 0
    finally:
        h.finish()


def test_an_unclear_reply_asks_for_a_thumb_and_keeps_the_note(tmp_path):
    h = Harness(tmp_path).start()
    try:
        h.send(reply("hmm, the commute", WOW_MSG))
        h.wait_text(lambda t: t == ASK_VERDICT_REPLY)
        ask = next(c for c in h.telegram.fake.calls("sendMessage") if c["text"] == ASK_VERDICT_REPLY)
        assert data(ask["reply_markup"]) == [f"fb:{h.jobs[0]}:up", f"fb:{h.jobs[0]}:down"]
        assert h.feedback.get(h.jobs[0], USER) is None
        h.send(press(h, f"fb:{h.jobs[0]}:down", message=h.telegram.fake.sent_ids[-1]))
        assert h.wait_toasts(1) == ["Saved 👎"]
        assert wait_for(lambda: h.feedback.get(h.jobs[0], USER) is not None)
        assert h.feedback.get(h.jobs[0], USER).note == "hmm, the commute"
    finally:
        h.finish()


# --- replies read by the model ------------------------------------------------------------------------------


def _reading(verdict, reason, note) -> httpx.Response:
    return nim_reply(json.dumps({"verdict": verdict, "reason_code": reason, "note": note}))


def test_a_reply_is_read_by_the_model(tmp_path, quiet_httpx, caplog):
    caplog.set_level(logging.DEBUG)
    nim = ScriptedLLM(_reading("down", "wrong_role", "not coding"))
    h = Harness(tmp_path, nim=nim).start()
    try:
        h.send(reply(f"that's trash, I'm not looking for coding. {EMAIL}", WOW_MSG))
        assert h.wait_text(lambda t: t.startswith("Noted")) == "Noted: 👎 Wrong role — “not coding”."
        saved = h.feedback.get(h.jobs[0], USER)
        assert (saved.verdict, saved.reason_code, saved.note) == ("down", "wrong_role", "not coding")
        body = json.dumps(nim.bodies[0])
        assert "[email]" in body and EMAIL not in body
        assert wait_for(lambda: len(h.telegram.edits()) == 1)
        assert labels(h.telegram.edits()[0]["reply_markup"])[1] == ["👍", "👎 · Wrong role ✓"]
        assert "coding" not in caplog.text and "trash" not in caplog.text
    finally:
        h.finish()


def test_a_model_failure_falls_back_to_the_words(tmp_path, quiet_httpx):
    nim = ScriptedLLM(nim_reply("", status=400))
    h = Harness(tmp_path, nim=nim).start()
    try:
        h.send(reply("#1 great one", DIGEST_MSG))
        assert h.wait_text(lambda t: t.startswith("Noted")) == "Noted #1: 👍 — “great one”."
        assert len(nim.requests) == 1
    finally:
        h.finish()


def test_without_consent_no_reply_reaches_a_model(tmp_path):
    nim = ScriptedLLM()
    h = Harness(tmp_path, nim=nim, consent=False).start()
    try:
        h.send(reply("not coding, bad", WOW_MSG))
        h.wait_text(lambda t: t.startswith("Noted"))
        assert nim.requests == []
    finally:
        h.finish()


# --- proposals from repeated 👎 --------------------------------------------------------------------------


def _rule_proposal() -> httpx.Response:
    return nim_reply(json.dumps({
        "kind": "proposal",
        "operations": [{"op": "add_rule", "kind": "block", "term": "<BLOCKED>", "match_mode": "exact"}],
    }))


def _down(h: Harness, job: int, reason: str) -> List[dict]:
    return [press(h, f"fb:{job}:down", message=OTHER_MSG), press(h, f"fr:{job}:{reason}", message=OTHER_MSG)]


def test_three_downs_for_one_reason_propose_a_change_once(tmp_path, quiet_httpx):
    nim = ScriptedLLM(_rule_proposal())
    h = Harness(tmp_path, nim=nim, jobs=5).start()
    try:
        base = h.version()
        h.send(*_down(h, h.jobs[0], "location"), *_down(h, h.jobs[1], "location"))
        h.wait_toasts(4)
        time.sleep(0.2)
        assert nim.requests == []  # two are not enough
        h.send(*_down(h, h.jobs[2], "location"))
        header = h.wait_text(lambda t: t.startswith("Based on your last"))
        assert header == "Based on your last 3 👎 (Location):"
        proposal = next(c for c in h.telegram.fake.calls("sendMessage") if any(
            (b or "").startswith("pc:") for b in data(c.get("reply_markup") or {"inline_keyboard": []})))
        assert h.telegram.texts().index(header) < h.telegram.texts().index(proposal["text"])
        prompt = json.dumps(nim.bodies[0], ensure_ascii=False)
        assert "‹TITLE 1›" in prompt and "‹TITLE 3›" in prompt  # job text is data: angle brackets defused
        assert h.version() == base  # nothing is applied without Confirm

        h.send(*_down(h, h.jobs[3], "location"))  # a fourth 👎 within 7 days asks nothing
        h.wait_toasts(8)
        time.sleep(0.2)
        assert len(nim.requests) == 1

        accept = next(b for b in data(proposal["reply_markup"]) if b.startswith("pc:") and b.endswith(":a"))
        h.send(callback_update(uid(), accept))
        assert wait_for(lambda: h.version() == base + 1)
        assert h.store.list_versions()[0].label == "llm feedback"

        h.offset = ASK_COOLDOWN_DAYS * DAY_SECONDS + 60  # a week later the reason may be asked again
        nim.queue(nim_reply(json.dumps({"kind": "none", "operations": []})))
        h.send(*_down(h, h.jobs[4], "location"))
        assert wait_for(lambda: len(nim.requests) == 2)
    finally:
        h.finish()


def test_a_feedback_proposal_replaces_a_pending_one_with_the_usual_notice(tmp_path, quiet_httpx):
    nim = ScriptedLLM(_rule_proposal())
    h = Harness(tmp_path, nim=nim).start()
    try:
        ConversationStore(h.db).put_pending(
            PendingChange(USER, "abcdef12", h.version(), "chat", "[]", None, time.time())
        )
        for job in h.jobs:
            h.send(*_down(h, job, "seniority"))
        h.wait_text(lambda t: t == conv.SUPERSEDED_REPLY)
        pending = ConversationStore(h.db).get_pending(USER)
        assert pending.mode == "feedback" and pending.change_id != "abcdef12"
    finally:
        h.finish()


def test_a_failed_draft_releases_the_weekly_claim(tmp_path, quiet_httpx):
    nim = ScriptedLLM(nim_reply("", status=400))
    h = Harness(tmp_path, nim=nim).start()
    try:
        for job in h.jobs:
            h.send(*_down(h, job, "language"))
        assert wait_for(lambda: len(nim.requests) == 1)
        assert wait_for(lambda: FeedbackStore(h.db).claim_ask("language", time.time()))  # free again
        assert not any(t.startswith("Based on") for t in h.telegram.texts())  # nothing reached the user
    finally:
        h.finish()


def test_no_proposal_without_consent_or_for_thumbs_up(tmp_path):
    nim = ScriptedLLM()
    h = Harness(tmp_path, nim=nim, consent=False).start()
    try:
        for job in h.jobs:
            h.send(*_down(h, job, "other"))
        h.wait_toasts(6)
        time.sleep(0.2)
        assert nim.requests == []
        assert FeedbackStore(h.db).claim_ask("other", time.time())  # never claimed
    finally:
        h.finish()


# --- /feedback ----------------------------------------------------------------------------------------------


def test_feedback_summary_and_clear(tmp_path):
    h = Harness(tmp_path, member=True).start()
    try:
        now = time.time()
        h.feedback.save(h.jobs[0], USER, "down", now, reason="location", note="<NOTE A>")
        h.feedback.save(h.jobs[1], USER, "up", now + 1)
        h.feedback.save(h.jobs[2], MEMBER, "down", now, reason="seniority")
        h.send(message_update(uid(), "/feedback"))
        summary = h.wait_text(lambda t: t.startswith("<b>Your feedback</b>"))
        assert "👍 1" in summary and "👎 1: Location 1" in summary
        assert "&lt;TITLE 2&gt;" in summary and "“&lt;NOTE A&gt;”" in summary
        assert "Seniority" not in summary  # the other member's ratings are theirs

        h.send(message_update(uid(), "/feedback clear"))
        h.wait_text(lambda t: t.startswith("Clear your 2 feedback ratings?"))
        ask = next(c for c in h.telegram.fake.calls("sendMessage")
                   if c["text"].startswith("Clear your") and c["chat_id"] == USER)
        clear, cancel = data(ask["reply_markup"])
        h.send(callback_update(uid(), clear, user_id=MEMBER, chat_id=MEMBER))  # not theirs to confirm
        assert h.wait_toasts(1) == ["Only the person who asked can confirm this."]
        assert h.feedback.get(h.jobs[0], USER) is not None
        h.send(callback_update(uid(), clear, message_id=ask and h.telegram.fake.sent_ids[-1]))
        h.wait_text(lambda t: t == "Cleared 2 feedback ratings.")
        assert h.feedback.get(h.jobs[0], USER) is None and h.feedback.get(h.jobs[2], MEMBER) is not None
        h.send(callback_update(uid(), clear))  # the same button again
        assert wait_for(lambda: h.telegram.toasts()[-1] is None and len(h.telegram.toasts()) == 3)
    finally:
        h.finish()


def test_feedback_shows_a_pending_feedback_proposal_and_tracks_its_buttons(tmp_path):
    h = Harness(tmp_path).start()
    try:
        ConversationStore(h.db).put_pending(
            PendingChange(USER, "abcdef12", h.version(), "feedback", "[]", 4242, time.time())
        )
        h.send(message_update(uid(), "/feedback"))
        h.wait_text(lambda t: "A proposal based on 👎 feedback is waiting" in t)
        call = next(c for c in h.telegram.fake.calls("sendMessage") if "proposal based on" in c["text"])
        assert data(call["reply_markup"]) == [f"pc:abcdef12:{h.version()}:a", f"pc:abcdef12:{h.version()}:c"]
        new_id = h.telegram.fake.sent_ids[-1]
        assert wait_for(lambda: ConversationStore(h.db).get_pending(USER).message_id == new_id)
        assert wait_for(lambda: any(e["message_id"] == 4242 and "reply_markup" not in e for e in h.telegram.edits()))
    finally:
        h.finish()


# --- review fixes -----------------------------------------------------------------------------------------


def test_a_feedback_proposal_never_replaces_an_interview_draft(tmp_path, quiet_httpx):
    nim = ScriptedLLM()
    h = Harness(tmp_path, nim=nim).start()
    try:
        ConversationStore(h.db).put_pending(
            PendingChange(USER, "abcdef12", h.version(), "onboarding", "[]", None, time.time())
        )
        for job in h.jobs:
            h.send(*_down(h, job, "seniority"))
        h.wait_toasts(6)
        assert wait_for(lambda: FeedbackStore(h.db).claim_ask("seniority", time.time()))  # released
        assert nim.requests == []
        assert ConversationStore(h.db).get_pending(USER).change_id == "abcdef12"
        assert conv.SUPERSEDED_REPLY not in h.telegram.texts()
    finally:
        h.finish()


def test_cancel_releases_a_queued_feedback_proposal_and_keeps_queued_readings(tmp_path):
    from src.bot.conversation import FeedbackDraft

    h = Harness(tmp_path)  # not started: the queue stays as it is
    service = h.router.conversation
    done = []
    assert service.queue_task(USER, lambda: None)
    assert service.queue_feedback_proposal(USER, FeedbackDraft(["x"], "<b>h</b>", done.append))
    replies = service.on_cancel(_cancel_update())
    assert done == [False]
    assert [b.action for b in service._buffers] == ["task"]
    assert replies[0].text == conv.NOTHING_TO_CANCEL_REPLY  # neither counts as something of the user's to cancel
    service.reset_memory()  # a new pairing: the readings of the old account go too
    assert service._buffers == []


def _cancel_update():
    from src.bot.updates import parse_update

    return parse_update(message_update(uid(), "/cancel"))


def test_a_failing_feedback_handler_answers_the_press_once(tmp_path, monkeypatch):
    import sqlite3

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(FeedbackStore, "save", locked)
    h = Harness(tmp_path).start()
    try:
        h.send(press(h, f"fb:{h.jobs[0]}:up"))
        h.send(message_update(uid(), "/help"))
        assert wait_for(lambda: any("/feedback" in t for t in h.telegram.texts()))
        assert len(h.telegram.toasts()) == 1
    finally:
        h.finish()


def test_a_button_pressed_while_the_model_reads_the_reply_wins(tmp_path, quiet_httpx):
    release = threading.Event()

    def slow(request):
        assert release.wait(5)
        return _reading("down", "wrong_role", "too far away")

    nim = ScriptedLLM(slow)
    h = Harness(tmp_path, nim=nim).start()
    try:
        job = h.jobs[0]
        h.send(reply("not for me, too far away", WOW_MSG))
        assert wait_for(lambda: len(nim.requests) == 1)
        h.send(press(h, f"fb:{job}:down"), press(h, f"fr:{job}:location"))
        h.wait_toasts(2)
        release.set()
        assert h.wait_text(lambda t: t.startswith("Noted")) == "Noted: 👎 Location — “too far away”."
        saved = h.feedback.get(job, USER)
        assert (saved.reason_code, saved.note) == ("location", "too far away")
    finally:
        release.set()
        h.finish()


def test_a_number_that_is_not_on_the_digest_message(tmp_path):
    h = Harness(tmp_path, jobs=4).start()
    try:
        h.feedback.record_sent(USER, 7003, [(6, h.jobs[3])], "digest", time.time())
        h.send(reply("#4 too junior", 7003))
        h.wait_text(lambda t: t == "This message shows #6; reply to the message with #4.")
        assert h.feedback.get(h.jobs[3], USER) is None
        h.send(reply("3 years asked, too junior, no", 7003))  # a bare number is text
        assert h.wait_text(lambda t: t.startswith("Noted")) == "Noted #6: 👎 — “3 years asked, too junior, no”."
    finally:
        h.finish()


def test_removing_a_member_removes_their_feedback(tmp_path):
    h = Harness(tmp_path, member=True).start()
    try:
        h.feedback.save(h.jobs[0], MEMBER, "down", time.time(), note="<NOTE>")
        h.send(message_update(uid(), "/remove_member 2"))
        assert wait_for(lambda: h.feedback.get(h.jobs[0], MEMBER) is None)
        assert h.feedback.lookup(MEMBER, MEMBER_WOW_MSG) == []
        assert h.feedback.lookup(USER, WOW_MSG) != []
    finally:
        h.finish()
