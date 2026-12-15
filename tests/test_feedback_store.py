"""FeedbackStore and migration 9: sent messages, one verdict per (job, member), proposal claims, retention."""
import sqlite3
from pathlib import Path

import pytest

from src.storage import migrations
from src.storage.db import Database
from src.storage.feedback import (
    ASK_COOLDOWN_DAYS,
    DAY_SECONDS,
    FEEDBACK_KEEP_DAYS,
    MAX_NOTE_CHARS,
    SENT_KEEP_DAYS,
    FeedbackStore,
    SentItem,
)
from src.storage.models import JobPosting

NOW = 1_800_000_000.0
USER, OTHER = 111, 222


def _job(n: int, **kw) -> JobPosting:
    base = dict(
        dedup_hash=f"fb_{n}", site="indeed", job_url=f"https://example.test/{n}", title=f"<TITLE {n}>",
        company=f"<CO {n}>", location="<LOCATION>", description="d" * 200,
    )
    base.update(kw)
    return JobPosting(**base)


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "fb.db")
    database.init_db()
    return database


def _jobs(db: Database, count: int):
    return [db.save_job(_job(n))[0] for n in range(count)]


# --- migration ---------------------------------------------------------------------------------------


def _tables(path: Path):
    conn = sqlite3.connect(path)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        conn.close()


def test_migration_9_on_an_existing_database(tmp_path: Path, monkeypatch):
    path = tmp_path / "m9.db"
    monkeypatch.setattr(migrations, "MIGRATIONS", [m for m in migrations.MIGRATIONS if m[0] <= 8])
    Database(path).init_db()
    monkeypatch.undo()
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO jobs (dedup_hash, site, job_url, title, company, location, description) "
        "VALUES ('h9', 'indeed', 'u', '<TITLE>', '<CO>', '<LOC>', 'd')"
    )
    conn.commit()
    conn.close()
    assert not {"sent_messages", "job_feedback", "feedback_asks"} & _tables(path)

    Database(path).init_db()
    Database(path).init_db()  # idempotent

    assert {"sent_messages", "job_feedback", "feedback_asks"} <= _tables(path)
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("SELECT name FROM schema_version WHERE version = 9").fetchone()[0] == "job_feedback"
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1  # existing rows untouched
    finally:
        conn.close()
    store = FeedbackStore(Database(path))
    before, after = store.save(1, USER, "down", NOW, reason="location")
    assert before is None and after.reason_code == "location"


# --- sent messages -----------------------------------------------------------------------------------


def test_record_and_lookup_sent_messages(db):
    a, b = _jobs(db, 2)
    store = FeedbackStore(db)
    store.record_sent(111, 500, [(1, a), (2, b)], "digest", NOW)
    store.record_sent(222, 900, [(1, a), (2, b)], "digest", NOW)
    store.record_sent(111, 501, [(1, a)], "wow", NOW)
    assert store.lookup(111, 500) == [SentItem(1, a, "digest"), SentItem(2, b, "digest")]
    assert store.lookup(222, 900) == [SentItem(1, a, "digest"), SentItem(2, b, "digest")]
    assert store.lookup(111, 501) == [SentItem(1, a, "wow")]
    assert store.lookup(111, 900) == []  # another chat's message id
    with pytest.raises(ValueError):
        store.record_sent(111, 1, [(1, a)], "other", NOW)


# --- one verdict per (job, member) ---------------------------------------------------------------------


def test_a_new_verdict_replaces_the_old_one_with_its_reason_and_note(db):
    (job,) = _jobs(db, 1)
    store = FeedbackStore(db)
    store.save(job, USER, "down", NOW, reason="location", note="<NOTE>")
    before, after = store.save(job, USER, "up", NOW + 5)
    assert before.verdict == "down"
    assert (after.verdict, after.reason_code, after.note, after.created_at) == ("up", None, None, NOW + 5)
    assert store.get(job, USER) == after


def test_the_same_verdict_again_changes_nothing(db):
    (job,) = _jobs(db, 1)
    store = FeedbackStore(db)
    _, first = store.save(job, USER, "down", NOW, reason="seniority", note="<NOTE>")
    before, after = store.save(job, USER, "down", NOW + 60)
    assert before == after == first  # reason, note and time kept
    _, reason = store.save(job, USER, "down", NOW + 90, reason="language")
    assert (reason.reason_code, reason.note, reason.created_at) == ("language", "<NOTE>", NOW + 90)


def test_members_have_their_own_verdicts(db):
    (job,) = _jobs(db, 1)
    store = FeedbackStore(db)
    store.save(job, USER, "up", NOW)
    store.save(job, OTHER, "down", NOW, reason="wrong_role")
    assert store.get(job, USER).verdict == "up"
    assert store.get(job, OTHER).verdict == "down"
    assert set(store.get_many([job], OTHER)) == {job}


def test_notes_are_capped_and_unknown_codes_refused(db):
    (job,) = _jobs(db, 1)
    store = FeedbackStore(db)
    _, after = store.save(job, USER, "down", NOW, note="x " * 400)
    assert len(after.note) <= MAX_NOTE_CHARS
    with pytest.raises(ValueError):
        store.save(job, USER, "meh", NOW)
    with pytest.raises(ValueError):
        store.save(job, USER, "down", NOW, reason="salary")


def test_feedback_on_a_job_that_does_not_exist_is_refused(db):
    with pytest.raises(sqlite3.IntegrityError):
        FeedbackStore(db).save(424242, USER, "up", NOW)


# --- reading -------------------------------------------------------------------------------------------


def test_count_down_counts_distinct_jobs_with_the_reason_in_the_window(db):
    jobs = _jobs(db, 4)
    store = FeedbackStore(db)
    store.save(jobs[0], USER, "down", NOW - 1, reason="location")
    store.save(jobs[0], OTHER, "down", NOW - 1, reason="location")  # the same job twice counts once
    store.save(jobs[1], USER, "down", NOW - 2, reason="location")
    store.save(jobs[2], USER, "down", NOW - 15 * DAY_SECONDS, reason="location")  # outside 14 days
    store.save(jobs[3], USER, "down", NOW - 3, reason="language")
    assert store.count_down("location", NOW - 14 * DAY_SECONDS) == 2


def test_examples_cap_each_verdict_newest_first_one_per_job(db):
    jobs = _jobs(db, 25)
    store = FeedbackStore(db)
    for i, job in enumerate(jobs[:12]):
        store.save(job, USER, "up", NOW - 100 + i)
    for i, job in enumerate(jobs[12:24]):
        store.save(job, USER, "down", NOW - 50 + i, reason="other")
    store.save(jobs[24], USER, "down", NOW - 61 * DAY_SECONDS)  # outside the window
    store.save(jobs[23], OTHER, "up", NOW - 200)  # an older reaction to a job already listed
    examples = store.examples(NOW - 60 * DAY_SECONDS, per_verdict=8)
    assert sum(1 for e in examples if e.feedback.verdict == "up") == 8
    assert sum(1 for e in examples if e.feedback.verdict == "down") == 8
    times = [e.feedback.created_at for e in examples]
    assert times == sorted(times, reverse=True)
    assert len({e.feedback.job_id for e in examples}) == len(examples)
    assert examples[0].title == "<TITLE 23>" and examples[0].company == "<CO 23>"
    assert jobs[24] not in {e.feedback.job_id for e in examples}


# --- proposal claims ----------------------------------------------------------------------------------


def test_claim_ask_once_per_reason_per_cooldown(db):
    store = FeedbackStore(db)
    assert store.claim_ask("location", NOW) is True
    assert store.claim_ask("location", NOW + 60) is False
    assert store.claim_ask("language", NOW + 60) is True  # per reason
    assert store.claim_ask("location", NOW + ASK_COOLDOWN_DAYS * DAY_SECONDS + 1) is True


def test_release_ask_undoes_only_its_own_claim(db):
    store = FeedbackStore(db)
    assert store.claim_ask("location", NOW)
    store.release_ask("location", NOW + 1)  # not this claim
    assert store.claim_ask("location", NOW + 2) is False
    store.release_ask("location", NOW)
    assert store.claim_ask("location", NOW + 3) is True


# --- retention ----------------------------------------------------------------------------------------


def test_prune_drops_old_rows_only(db):
    a, b = _jobs(db, 2)
    store = FeedbackStore(db)
    store.record_sent(111, 1, [(1, a)], "wow", NOW - (SENT_KEEP_DAYS + 1) * DAY_SECONDS)
    store.record_sent(111, 2, [(1, b)], "wow", NOW - (SENT_KEEP_DAYS - 1) * DAY_SECONDS)
    store.save(a, USER, "down", NOW - (FEEDBACK_KEEP_DAYS + 1) * DAY_SECONDS, note="<OLD NOTE>")
    store.save(b, USER, "up", NOW - (FEEDBACK_KEEP_DAYS - 1) * DAY_SECONDS)
    store.claim_ask("location", NOW - (ASK_COOLDOWN_DAYS + 1) * DAY_SECONDS)

    assert store.prune(NOW) == {"sent_messages": 1, "feedback": 1, "asks": 1}
    assert store.lookup(111, 1) == [] and store.lookup(111, 2) != []
    assert store.get(a, USER) is None and store.get(b, USER) is not None
    assert store.prune(NOW) == {"sent_messages": 0, "feedback": 0, "asks": 0}


def test_clear_user_and_clear_all(db):
    a, b = _jobs(db, 2)
    store = FeedbackStore(db)
    store.save(a, USER, "up", NOW)
    store.save(b, USER, "down", NOW)
    store.save(a, OTHER, "down", NOW)
    store.record_sent(111, 7, [(1, a)], "wow", NOW)
    assert store.clear_user(USER) == 2
    assert store.get(a, OTHER) is not None
    store.claim_ask("other", NOW)
    store.clear_all()
    assert store.get(a, OTHER) is None and store.lookup(111, 7) == []
    assert store.claim_ask("other", NOW) is True


def test_deleting_a_job_removes_its_feedback_and_messages(db):
    (job,) = _jobs(db, 1)
    store = FeedbackStore(db)
    store.save(job, USER, "up", NOW)
    store.record_sent(111, 7, [(1, job)], "wow", NOW)
    with db._get_connection() as conn:
        conn.execute("DELETE FROM jobs WHERE id = ?", (job,))
    assert store.get(job, USER) is None and store.lookup(111, 7) == []


def test_rehash_moves_feedback_and_messages_to_the_kept_row(db):
    keeper = db.save_job(_job(1, title="Coach & Mentor"))[0]
    duplicate = db.save_job(_job(2, title="Coach and Mentor", company="<CO 1>"))[0]
    with db._get_connection() as conn:  # an old hash that no longer matches the normalisation
        conn.execute("UPDATE jobs SET dedup_hash = 'legacy-dup' WHERE id = ?", (duplicate,))
    store = FeedbackStore(db)
    store.save(duplicate, USER, "down", NOW, reason="seniority")
    store.save(duplicate, OTHER, "up", NOW)
    store.save(keeper, OTHER, "down", NOW)  # OTHER rated both: the keeper's verdict stays
    store.record_sent(111, 9, [(1, duplicate)], "wow", NOW)

    stats = db.rehash_all()

    assert stats["merged"] == 1
    assert store.get(keeper, USER).reason_code == "seniority"
    assert store.get(keeper, OTHER).verdict == "down"
    assert store.lookup(111, 9) == [SentItem(1, keeper, "wow")]
