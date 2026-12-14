"""Storage of the extracted facts, the fit verdicts and the reject cause (migration 8 columns)."""
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.evaluator.schemas import JobEvaluationResult as PydanticResult
from src.storage.db import Database, compute_dedup_hash
from src.storage.models import JobEvaluationResult, JobPosting

FIT_COLUMNS = (
    "eval_work_mode", "eval_office_city", "eval_required_languages", "eval_location_verdict",
    "eval_location_reason", "eval_language_verdict", "eval_language_checks", "eval_reject_cause",
)


@pytest.fixture
def db(tmp_path: Path) -> Database:
    database = Database(tmp_path / "fit.db")
    database.init_db()
    return database


def _job(name: str, **kw) -> JobPosting:
    return JobPosting(
        dedup_hash=compute_dedup_hash("Co " + name, "Designer " + name, "Lisbon"),
        site="linkedin",
        job_url=f"https://example.test/{name}",
        title="Designer " + name,
        company="Co " + name,
        location="Lisbon, Portugal",
        description="A sufficiently descriptive design vacancy text.",
        **kw,
    )


def _raw(db: Database, job_id: int) -> dict:
    conn = sqlite3.connect(db.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return dict(conn.execute(f"SELECT {', '.join(FIT_COLUMNS)} FROM jobs WHERE id = ?", (job_id,)).fetchone())
    finally:
        conn.close()


def _sql(db: Database, sql: str, params=()) -> None:
    conn = sqlite3.connect(db.db_path)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _fact_result(**overrides) -> PydanticResult:
    data = {
        "score": 7.5, "summary": "A valid summary text.", "reasoning": "r",
        "work_mode": "hybrid", "office_city": "Porto",
        "required_languages": [{"code": "en", "level": "C1", "required": True, "quote": "C1 English"},
                               {"code": "de", "level": None, "required": False}],
    }
    data.update(overrides)
    result = PydanticResult.model_validate(data)
    result.raw_score = 7.5
    result.location_verdict = "ok"
    result.location_reason = "city_ok"
    result.language_verdict = "ok"
    result.language_checks = [{"code": "en", "need": "C1", "have": "C1", "verdict": "ok"}]
    result.reject_cause = None
    return result


def test_fact_mode_round_trip(db):
    job_id, _ = db.save_job(_job("a"))
    db.update_evaluation(job_id, _fact_result())
    loaded = db.get_job_by_id(job_id)
    assert loaded.eval_work_mode == "hybrid"
    assert loaded.eval_office_city == "Porto"
    assert loaded.eval_required_languages == [
        {"code": "en", "level": "C1", "required": True, "quote": "C1 English"},
        {"code": "de", "level": None, "required": False, "quote": ""},
    ]
    assert (loaded.eval_location_verdict, loaded.eval_location_reason) == ("ok", "city_ok")
    assert loaded.eval_language_verdict == "ok"
    assert loaded.eval_language_checks == [{"code": "en", "need": "C1", "have": "C1", "verdict": "ok"}]
    assert loaded.eval_reject_cause is None


def test_outside_fact_mode_stores_null_facts_but_the_cause(db):
    job_id, _ = db.save_job(_job("b"))
    result = PydanticResult.model_validate({"score": 2.0, "summary": "A valid summary text.", "reasoning": "r"})
    result.reject_cause = "dealbreaker"
    db.update_evaluation(job_id, result)
    raw = _raw(db, job_id)
    assert raw == {**{c: None for c in FIT_COLUMNS}, "eval_reject_cause": "dealbreaker"}
    loaded = db.get_job_by_id(job_id)
    assert loaded.eval_required_languages == [] and loaded.eval_language_checks == []
    assert loaded.eval_reject_cause == "dealbreaker"


def test_location_only_stores_null_language_checks(db):
    job_id, _ = db.save_job(_job("c"))
    result = _fact_result(required_languages=[])
    result.language_verdict = None
    result.language_checks = []
    db.update_evaluation(job_id, result)
    raw = _raw(db, job_id)
    assert raw["eval_required_languages"] == "[]"
    assert raw["eval_language_checks"] is None and raw["eval_language_verdict"] is None


def test_dataclass_result_leaves_the_new_columns_null(db):
    job_id, _ = db.save_job(_job("d"))
    db.update_evaluation(job_id, JobEvaluationResult(score=7.0, is_wow=False, summary="s", reasoning="r"))
    assert _raw(db, job_id) == {c: None for c in FIT_COLUMNS}


def test_a_new_evaluation_overwrites_old_facts(db):
    job_id, _ = db.save_job(_job("e"))
    db.update_evaluation(job_id, _fact_result())
    db.update_evaluation(
        job_id, PydanticResult.model_validate({"score": 7.0, "summary": "A valid summary text.", "reasoning": "r"})
    )
    assert _raw(db, job_id) == {c: None for c in FIT_COLUMNS}


@pytest.mark.parametrize("damaged", ["{not json", '{"code": "en"}', "42", "null"])
def test_damaged_json_reads_as_empty(db, damaged):
    job_id, _ = db.save_job(_job("f"))
    db.update_evaluation(job_id, _fact_result())
    _sql(db, "UPDATE jobs SET eval_required_languages = ?, eval_language_checks = ? WHERE id = ?",
         (damaged, damaged, job_id))
    loaded = db.get_job_by_id(job_id)
    assert loaded.eval_required_languages == [] and loaded.eval_language_checks == []
    assert loaded.eval_work_mode == "hybrid"


# --- apply_rebucket with verdicts ---------------------------------------------------------------------


def test_apply_rebucket_writes_verdicts_and_cause(db):
    job_id, _ = db.save_job(_job("g"))
    db.update_evaluation(job_id, _fact_result(), notification_status="pending")
    _sql(db, "UPDATE jobs SET eval_is_wow = 1 WHERE id = ?", (job_id,))
    columns = {
        "eval_location_verdict": "mismatch", "eval_location_reason": "city_outside",
        "eval_language_verdict": "gap",
        "eval_language_checks": [{"code": "en", "need": "C1", "have": "B1", "verdict": "gap"}],
        "eval_reject_cause": "location",
    }
    assert db.apply_rebucket([(job_id, 2.0, "dismissed", columns)]) == 1
    loaded = db.get_job_by_id(job_id)
    assert (loaded.eval_score, loaded.notification_status, loaded.eval_is_wow) == (2.0, "dismissed", False)
    assert (loaded.eval_location_verdict, loaded.eval_location_reason) == ("mismatch", "city_outside")
    assert loaded.eval_language_checks == [{"code": "en", "need": "C1", "have": "B1", "verdict": "gap"}]
    assert loaded.eval_reject_cause == "location"
    assert loaded.eval_work_mode == "hybrid"  # facts are never touched


def test_apply_rebucket_clears_verdicts_and_keeps_its_guard(db):
    pending_id, _ = db.save_job(_job("h"))
    sent_id, _ = db.save_job(_job("i"))
    for job_id in (pending_id, sent_id):
        db.update_evaluation(job_id, _fact_result(), notification_status="pending")
    db.mark_instant_sent(sent_id)
    cleared = {
        "eval_location_verdict": None, "eval_location_reason": None, "eval_language_verdict": None,
        "eval_language_checks": None, "eval_reject_cause": None,
    }
    assert db.apply_rebucket([(pending_id, 7.5, "pending", cleared), (sent_id, 1.0, "dismissed", cleared)]) == 1
    assert _raw(db, pending_id)["eval_location_verdict"] is None
    assert _raw(db, pending_id)["eval_language_checks"] is None
    assert _raw(db, sent_id)["eval_location_verdict"] == "ok"


def test_apply_rebucket_three_tuples_leave_verdicts_alone(db):
    job_id, _ = db.save_job(_job("j"))
    db.update_evaluation(job_id, _fact_result(), notification_status="pending")
    assert db.apply_rebucket([(job_id, 6.0, "dismissed")]) == 1
    assert _raw(db, job_id)["eval_location_verdict"] == "ok"


def test_apply_rebucket_refuses_unknown_columns(db):
    job_id, _ = db.save_job(_job("k"))
    db.update_evaluation(job_id, _fact_result(), notification_status="pending")
    with pytest.raises(ValueError):
        db.apply_rebucket([(job_id, 6.0, "dismissed", {"eval_score; DROP TABLE jobs": 1})])


# --- recent rejects -----------------------------------------------------------------------------------


def _evaluated(db, name, *, score, cause=None, facts=False, hard=False, raw=None, days_ago=0, status="dismissed"):
    job_id, _ = db.save_job(_job(name))
    data = {"score": score, "summary": "A valid summary text.", "reasoning": "r", "hard_reject": hard}
    if facts:
        data["work_mode"] = "remote"
    result = PydanticResult.model_validate(data)
    result.raw_score = raw if raw is not None else score
    result.reject_cause = cause
    db.update_evaluation(job_id, result, notification_status=status)
    when = (datetime.now(timezone.utc) - timedelta(days=days_ago, minutes=job_id)).isoformat()
    _sql(db, "UPDATE jobs SET evaluated_at = ? WHERE id = ?", (when, job_id))
    return job_id


def test_get_recent_rejects(db):
    location = _evaluated(db, "loc", score=2.0, cause="location", facts=True, raw=9.0)
    _evaluated(db, "stretch", score=1.5, facts=True, raw=2.5)  # facts, no cause: not rejected
    legacy_hard = _evaluated(db, "hard", score=2.0, hard=True, raw=8.0)
    _sql(db, "UPDATE jobs SET eval_reject_cause = NULL WHERE id = ?", (legacy_hard,))
    legacy_low = _evaluated(db, "low", score=2.0, raw=8.0)
    _evaluated(db, "fine", score=7.0, status="pending")
    _evaluated(db, "old", score=2.0, cause="language", facts=True, days_ago=10)
    sent = _evaluated(db, "sent", score=2.0, cause="title", status="pending")
    db.mark_digest_sent([sent])
    db.save_job(_job("queued"))

    rejects = db.get_recent_rejects()
    assert [j.id for j in rejects] == [location, legacy_hard, legacy_low, sent]
    assert rejects[0].eval_reject_cause == "location"
    assert [j.id for j in db.get_recent_rejects(days=30)][-1] != location
    assert len(db.get_recent_rejects(days=30)) == 5
    assert [j.id for j in db.get_recent_rejects(limit=2)] == [location, legacy_hard]


def test_get_recent_prefiltered_days_filter(db):
    for n in range(3):
        db.save_job(JobPosting(
            dedup_hash=f"pf-{n}", site="linkedin", job_url=f"https://example.test/pf{n}", title=f"Title {n}",
            company="Example Co", location="Lisbon", description="", pre_filtered=True,
            pre_filter_reason="EXCLUDED_TITLE_TRAP: 'x'",
        ))
    _sql(db, "UPDATE jobs SET created_at = datetime('now', '-9 days') WHERE dedup_hash = 'pf-0'")
    assert len(db.get_recent_prefiltered()) == 3
    assert [d.title for d in db.get_recent_prefiltered(days=7)] == ["Title 2", "Title 1"]
    assert len(db.get_recent_prefiltered(limit=100, days=30)) == 3
