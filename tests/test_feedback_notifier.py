"""The 👍 / 👎 buttons on alerts and digests, and the notifier recording every delivered copy (no network)."""
import json
from pathlib import Path
from typing import List

import httpx
import pytest

from src.i18n import t
from src.notifier.telegram_notifier import TelegramNotifier
from src.notifier.templates import (
    digest_markup,
    format_digest_chunks,
    format_digest_messages,
    format_wow_alert,
    reason_rows,
    verdict_row,
    wow_markup,
)
from src.storage.db import Database
from src.storage.feedback import FeedbackStore, SentItem
from src.storage.models import JobPosting

OWNER, MEMBER = 111, 222


def _job(n: int, job_id=None, score: float = 9.0) -> JobPosting:
    return JobPosting(
        id=job_id, dedup_hash=f"n{n}", site="indeed", job_url=f"https://example.test/{n}", title=f"<TITLE {n}>",
        company="<CO>", location="<LOCATION>", description="d", eval_score=score, eval_is_wow=True,
        eval_summary_uk="<SUMMARY>", eval_reasoning="<REASONING>",
    )


class FakeApi:
    """sendMessage answers with increasing message ids; ``fail`` chats get HTTP 400."""

    def __init__(self, fail=(), no_id=False):
        self.fail = {str(c) for c in fail}
        self.no_id = no_id
        self.sent: List[dict] = []
        self.next_id = 500

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if str(body["chat_id"]) in self.fail:
            return httpx.Response(400, json={"ok": False, "description": "Bad Request: chat not found"})
        self.sent.append(body)
        self.next_id += 1
        result = {"chat": {"id": int(body["chat_id"])}}
        if not self.no_id:
            result["message_id"] = self.next_id
        return httpx.Response(200, json={"ok": True, "result": result})


@pytest.fixture
def store(tmp_path: Path) -> FeedbackStore:
    db = Database(tmp_path / "n.db")
    db.init_db()
    return FeedbackStore(db)


def _saved(store: FeedbackStore, n: int) -> int:
    return store._db.save_job(_job(n))[0]


def _notifier(api: FakeApi, store=None, members=(MEMBER,)) -> TelegramNotifier:
    notifier = TelegramNotifier("fake-token", str(OWNER), client=httpx.Client(transport=httpx.MockTransport(api.handler)))
    notifier.extra_chat_ids = [str(m) for m in members]
    notifier.sent_log = store
    return notifier


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr("src.notifier.telegram_notifier.time.sleep", lambda s: None)


# --- markup ----------------------------------------------------------------------------------------------


def test_wow_alert_keeps_its_text_and_url_button_and_adds_the_feedback_row():
    without_id, _ = format_wow_alert(_job(1))
    text, markup = format_wow_alert(_job(1, job_id=42))
    assert text == without_id  # the text never depends on the buttons
    rows = markup["inline_keyboard"]
    assert rows[0] == [{"text": t("wow_button", None), "url": "https://example.test/1"}]
    assert rows[1] == [
        {"text": "👍", "callback_data": "fb:42:up"},
        {"text": "👎", "callback_data": "fb:42:down"},
    ]
    assert format_wow_alert(_job(1))[1] == {"inline_keyboard": [rows[0]]}  # no stored id: as before


def test_digest_markup_has_one_row_per_item():
    markup = digest_markup([(1, 10), (2, 11), (3, 12)], "en")
    assert [[b["text"] for b in row] for row in markup["inline_keyboard"]] == [
        ["#1 👍", "#1 👎"], ["#2 👍", "#2 👎"], ["#3 👍", "#3 👎"],
    ]
    assert markup["inline_keyboard"][1][1]["callback_data"] == "fb:11:down"
    assert digest_markup([], "en") is None


def test_chosen_state_and_reasons():
    assert [b["text"] for b in verdict_row(5, "en", state=("up", None))] == ["👍 ✓", "👎"]
    assert [b["text"] for b in verdict_row(5, "en", 2, ("down", "location"))] == ["#2 👍", "#2 👎 · Location ✓"]
    rows = reason_rows(5, "en")
    assert [b["text"] for row in rows for b in row] == [
        "Wrong role", "Location", "Language", "Seniority", "Requirements too far", "Other (reply with why)",
    ]
    assert rows[0][0]["callback_data"] == "fr:5:wrong_role"
    marked = wow_markup(_job(1, job_id=5), "en", reasons=True)["inline_keyboard"]
    assert marked[0][0]["url"] and marked[1:] == rows
    digest = digest_markup([(1, 5), (2, 6)], "en", reasons_for=2)["inline_keyboard"]
    assert digest[0][0]["text"] == "#1 👍" and digest[1][0]["callback_data"] == "fr:6:wrong_role"


def test_labels_come_from_the_language_tables():
    assert [b["text"] for row in reason_rows(5, "uk") for b in row][0] == t("fb_reason_wrong_role", "uk")
    assert t("fb_reason_wrong_role", "uk") != t("fb_reason_wrong_role", "en")


def test_callback_data_stays_under_64_bytes():
    big = 10 ** 12 - 1
    buttons = verdict_row(big, "uk", 99, ("down", "requirements")) + [b for row in reason_rows(big, "uk", 99) for b in row]
    assert all(len(b["callback_data"].encode()) <= 64 for b in buttons)


def test_digest_messages_keep_the_chunk_text_and_list_their_items():
    jobs = [_job(n, job_id=100 + n, score=7.0) for n in range(1, 4)]
    messages = format_digest_messages(jobs, "2026-12-15", lang="en")
    assert [text for text, _ in messages] == format_digest_chunks(jobs, "2026-12-15", lang="en")
    assert [(n, job.id) for _, shown in messages for n, job in shown] == [(1, 101), (2, 102), (3, 103)]


# --- recording delivered copies -------------------------------------------------------------------------


def test_wow_alert_is_recorded_for_every_member(store):
    job_id = _saved(store, 1)
    api = FakeApi()
    assert _notifier(api, store).send_wow_alert(_job(1, job_id=job_id)) is True
    assert [b["chat_id"] for b in api.sent] == [str(OWNER), str(MEMBER)]
    assert store.lookup(OWNER, 501) == [SentItem(1, job_id, "wow")]
    assert store.lookup(MEMBER, 502) == [SentItem(1, job_id, "wow")]
    assert api.sent[0]["reply_markup"]["inline_keyboard"][1][0]["callback_data"] == f"fb:{job_id}:up"


def test_a_failed_copy_records_nothing_and_the_return_value_is_unchanged(store):
    job_id = _saved(store, 1)
    api = FakeApi(fail=[MEMBER])
    notifier = _notifier(api, store)
    assert notifier.send_wow_alert(_job(1, job_id=job_id)) is True  # one member got it
    assert store.lookup(OWNER, 501) == [SentItem(1, job_id, "wow")]
    assert store.lookup(MEMBER, 502) == []

    everyone_fails = _notifier(FakeApi(fail=[OWNER, MEMBER]), store)
    assert everyone_fails.send_wow_alert(_job(1, job_id=job_id)) is False
    assert everyone_fails.send_message("<b>x</b>") is False
    assert _notifier(FakeApi(), store).send_message("<b>x</b>") is True  # still a bool


def test_digest_chunks_are_recorded_with_their_item_numbers(store):
    ids = [_saved(store, n) for n in range(1, 4)]
    jobs = [_job(n, job_id=ids[n - 1], score=7.0) for n in range(1, 4)]
    api = FakeApi()
    notifier = _notifier(api, store, members=())
    sent = notifier.send_daily_digest(jobs, "2026-12-15", lang="en")
    assert sent == notifier.last_digest_total == len(api.sent)
    recorded = [item for n in range(501, 501 + sent) for item in store.lookup(OWNER, n)]
    assert [(i.item_no, i.job_id, i.kind) for i in recorded] == [(n, ids[n - 1], "digest") for n in range(1, 4)]
    first = api.sent[0]["reply_markup"]["inline_keyboard"]
    assert first[0][0] == {"text": "#1 👍", "callback_data": f"fb:{ids[0]}:up"}


def test_nothing_is_recorded_without_a_message_id_or_a_log(store):
    job_id = _saved(store, 1)
    assert _notifier(FakeApi(no_id=True), store).send_wow_alert(_job(1, job_id=job_id)) is True
    assert _notifier(FakeApi(), None).send_wow_alert(_job(1, job_id=job_id)) is True
    with store._db._get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sent_messages").fetchone()[0] == 0


def test_a_recording_failure_never_breaks_the_send(store, caplog):
    class Broken:
        def record_sent(self, *args):
            raise RuntimeError("<SECRET TEXT>")

    assert _notifier(FakeApi(), Broken()).send_wow_alert(_job(1, job_id=7)) is True
    assert "RuntimeError" in caplog.text and "<SECRET TEXT>" not in caplog.text


def test_each_copy_is_recorded_before_the_next_member_is_sent(store):
    job_id = _saved(store, 1)
    api = FakeApi()
    seen_before_member = []
    handler = api.handler

    def checking(request):
        if json.loads(request.content)["chat_id"] == str(MEMBER):
            seen_before_member.append(store.lookup(OWNER, 501))
        return handler(request)

    api.handler = checking
    assert _notifier(api, store).send_wow_alert(_job(1, job_id=job_id)) is True
    assert seen_before_member == [[SentItem(1, job_id, "wow")]]  # a reply to the first copy already finds it
