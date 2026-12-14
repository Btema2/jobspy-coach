"""The run log (``cycle_log``), ``health_state`` and the window queries behind the morning message (no network)."""
from datetime import datetime, timedelta, timezone

from src.health.records import (
    AI_DOWN,
    AI_OK,
    SKIP_PAUSED,
    BoardCounts,
    CycleRecord,
    boards_from_json,
    boards_to_json,
)
from src.storage.db import Database
from src.storage.models import JobPosting

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _db(tmp_path) -> Database:
    db = Database(tmp_path / "health.db")
    db.init_db()
    return db


def _record(hours_ago: float, **kw) -> CycleRecord:
    start = NOW - timedelta(hours=hours_ago)
    return CycleRecord(started_at=start, ended_at=start + timedelta(minutes=10), **kw)


def _job(n: int, **kw) -> JobPosting:
    base = dict(
        dedup_hash=f"h{n}", site="indeed", job_url=f"https://example.test/{n}", title=f"Role {n}",
        company="Co", location="Berlin", description="d" * 200,
    )
    base.update(kw)
    return JobPosting(**base)


def _set(db: Database, job_id: int, **cols) -> None:
    keys = ", ".join(f"{k} = ?" for k in cols)
    with db._get_connection() as conn:
        conn.execute(f"UPDATE jobs SET {keys} WHERE id = ?", (*cols.values(), job_id))


def _ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).isoformat()


def _sqlite_ago(hours: float) -> str:
    return (NOW - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")


# --- records -----------------------------------------------------------------------------------------


def test_boards_round_trip_and_malformed_json_reads_as_empty():
    boards = (("linkedin", BoardCounts(0, 0, 3, (("blocked (429)", 3),))), ("indeed", BoardCounts(2, 1, 0)))
    assert boards_from_json(boards_to_json(boards)) == boards
    for bad in (None, "", "not json", "[1, 2]", '{"x": 5}', '{"x": {"ok": "many", "reasons": [[1, 2], "y"]}}'):
        parsed = boards_from_json(bad)
        assert all(isinstance(c, BoardCounts) for _, c in parsed)
    assert boards_from_json('{"x": {"ok": "many", "failed": -1}}') == (("x", BoardCounts(0, 0, 0)),)


def test_record_properties():
    rec = _record(1, calls_ok=0, calls_empty=0, calls_failed=4, new_jobs=2, prefiltered=3)
    assert rec.scraped and rec.all_failed and rec.total_new == 5
    assert not _record(1, skip_reason=SKIP_PAUSED, calls_failed=1).scraped
    assert not _record(1).scraped  # no calls: every board was skipped


# --- cycle_log ---------------------------------------------------------------------------------------


def test_record_cycle_and_read_back_in_order(tmp_path):
    db = _db(tmp_path)
    boards = (("linkedin", BoardCounts(1, 0, 2, (("blocked (429)", 2),))),)
    db.record_cycle(_record(2, calls_ok=1, calls_failed=2, boards=boards, new_jobs=3, ai_state=AI_OK, evaluated=3))
    db.record_cycle(_record(8, skip_reason=SKIP_PAUSED, ai_state=AI_DOWN, error="RuntimeError"))

    cycles = db.get_cycles_since(NOW - timedelta(hours=24))
    assert [c.skip_reason for c in cycles] == [SKIP_PAUSED, None]  # oldest first
    assert cycles[1].board("linkedin") == boards[0][1]
    assert cycles[1].evaluated == 3 and cycles[0].error == "RuntimeError"
    assert db.get_cycles_since(NOW - timedelta(hours=4)) == [cycles[1]]
    assert db.get_last_cycle_before(NOW - timedelta(hours=4)) == cycles[0]
    assert db.get_last_cycle_before(NOW - timedelta(hours=9)) is None


def test_record_cycle_prunes_rows_older_than_the_keep_window(tmp_path):
    db = _db(tmp_path)
    db.record_cycle(_record(24 * 40))
    db.record_cycle(_record(24 * 29))
    db.record_cycle(_record(1))
    assert len(db.get_cycles_since(NOW - timedelta(days=60))) == 2


def test_health_state_values(tmp_path):
    db = _db(tmp_path)
    assert db.get_health_value("last_morning_at") is None
    db.set_health_value("last_morning_at", "a")
    db.set_health_value("last_morning_at", "b")
    assert db.get_health_value("last_morning_at") == "b"


# --- window queries ---------------------------------------------------------------------------------


def _scored(db, n, score, hours_ago=2.0, status="dismissed", **cols):
    job_id, _ = db.save_job(_job(n))
    _set(db, job_id, eval_status="evaluated", eval_score=score, notification_status=status,
         evaluated_at=_ago(hours_ago), created_at=_sqlite_ago(hours_ago), **cols)
    return job_id


def test_window_job_counts(tmp_path):
    db = _db(tmp_path)
    since = NOW - timedelta(hours=24)
    _scored(db, 1, 5.0, eval_hard_reject=0, eval_is_core_role=1)
    _scored(db, 2, 1.0, eval_hard_reject=1, eval_is_core_role=0)
    _scored(db, 3, 6.0, eval_is_core_role=0)
    _scored(db, 4, 9.0, status="instant_sent", instant_sent_at=_ago(3))
    _scored(db, 5, 7.0, hours_ago=30)  # before the window: not counted
    old_sent = _scored(db, 6, 7.0, hours_ago=30, status="digest_sent")
    _set(db, old_sent, digest_sent_at=_ago(1))  # sent inside the window by /digest
    dropped, _ = db.save_job(_job(7, pre_filtered=True, pre_filter_rule="block:exact:junior"))
    db.save_job(_job(8))  # unprocessed: backlog

    counts = db.get_window_job_counts(since, threshold=6.5)
    assert counts.new_jobs == 6  # 1-4, 7, 8 were created inside the window
    assert counts.dropped == 1
    assert counts.scored == 4
    assert counts.reached == 1
    assert counts.hard_rejects == 1
    assert counts.not_core == 2
    assert counts.already_sent == 2
    assert counts.backlog == 1


def test_drop_breakdown_groups_by_rule_and_reason(tmp_path):
    db = _db(tmp_path)
    for n, rule, reason in [
        (1, "block:exact:junior", "EXCLUDED"), (2, "block:exact:junior", "EXCLUDED"),
        (3, None, "DESCRIPTION_TOO_SHORT: length=5 (min 150)"), (4, None, "DESCRIPTION_TOO_SHORT: words=3 (min 30)"),
        (5, "seed:soft:EXCLUDED_TITLE_TRAP", "EXCLUDED_TITLE_TRAP"),
    ]:
        db.save_job(_job(n, pre_filtered=True, pre_filter_rule=rule, pre_filter_reason=reason))
    old, _ = db.save_job(_job(6, pre_filtered=True, pre_filter_rule="block:exact:junior"))
    _set(db, old, created_at=_sqlite_ago(48))

    rows = db.get_drop_breakdown(NOW - timedelta(hours=24))
    assert sorted(rows, key=str) == sorted([
        ("block:exact:junior", "EXCLUDED", 2),
        (None, "DESCRIPTION_TOO_SHORT: length=5 (min 150)", 1),
        (None, "DESCRIPTION_TOO_SHORT: words=3 (min 30)", 1),
        ("seed:soft:EXCLUDED_TITLE_TRAP", "EXCLUDED_TITLE_TRAP", 1),
    ], key=str)


def test_closest_misses_and_summary_rows(tmp_path):
    db = _db(tmp_path)
    since = NOW - timedelta(hours=24)
    _scored(db, 1, 5.0)
    _scored(db, 2, 6.2)
    _scored(db, 3, 3.0)
    _scored(db, 4, 5.9)
    _scored(db, 5, 6.4, hours_ago=30)  # outside the window
    _scored(db, 6, 7.0, status="pending")  # waiting for the digest: not a miss

    misses = db.get_closest_misses(since, limit=3)
    assert [j.eval_score for j in misses] == [6.2, 5.9, 5.0]
    below = db.get_scored_below(since, threshold=6.5, limit=10)
    assert [j.eval_score for j in below] == [6.2, 5.9, 5.0, 3.0]
    assert len(db.get_scored_below(since, threshold=6.5, limit=2)) == 2
