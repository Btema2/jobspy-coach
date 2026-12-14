"""The daemon side of the health report: the run log, the health alerts and the morning message (no network)."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.evaluator.errors import ConfigurationError
from src.health.records import AI_DOWN, AI_NO_KEY, AI_OK, SKIP_NO_PROFILE, SKIP_PAUSED, utc_iso
from src.health.summary import MissSummaryReply
from src.scheduler.daemon import (
    LAST_MORNING_KEY,
    STOPPED_PROVIDERS_UNAVAILABLE,
    DaemonService,
    EvalSummary,
)
from src.scraper.outcome import STATUS_EMPTY, STATUS_FAILED, STATUS_OK, ScrapeOutcome
from tests.test_daemon_report import FakeScraper, _digest_daemon, _make, _pending_for_digest, _posting, _q

FAILED_LI = ScrapeOutcome(postings=[], rows=0, status=STATUS_FAILED, error="HTTP 429 from guest api")
FAILED_INDEED = ScrapeOutcome(postings=[], rows=0, status=STATUS_FAILED, error="boom")


def _cycles(daemon: DaemonService):
    return daemon.db.get_cycles_since(datetime.now(timezone.utc) - timedelta(days=1))


def _scored_miss(daemon: DaemonService, n: int, score: float) -> None:
    job_id, _ = daemon.db.save_job(_posting(2000 + n))
    with daemon.db._get_connection() as conn:
        conn.execute(
            "UPDATE jobs SET eval_status='evaluated', notification_status='dismissed', eval_score=?, "
            "evaluated_at=?, eval_cons=? WHERE id=?",
            (score, utc_iso(datetime.now(timezone.utc)), '["Needs German"]', job_id),
        )


# --- run log -----------------------------------------------------------------------------------------


def test_every_daemon_cycle_writes_one_run_log_row(tmp_path):
    outcomes = {
        ("Q1", "linkedin"): FAILED_LI,
        ("Q1", "indeed"): ScrapeOutcome(postings=[_posting(1), _posting(2, pre_filtered=True)], rows=2, status=STATUS_OK),
    }
    daemon, _ = _make(tmp_path, FakeScraper(outcomes), [_q("Q1", ["linkedin", "indeed"])],
                      summary=EvalSummary(1, 0, 0, 0, None))
    daemon.run_pipeline_cycle_report()

    (cycle,) = _cycles(daemon)
    assert cycle.skip_reason is None
    assert (cycle.calls_ok, cycle.calls_empty, cycle.calls_failed) == (1, 0, 1)
    assert (cycle.new_jobs, cycle.prefiltered, cycle.evaluated, cycle.ai_state) == (1, 1, 1, AI_OK)
    linkedin = cycle.board("linkedin")
    assert (linkedin.failed, linkedin.reasons) == (1, (("blocked (429)", 1),))
    assert cycle.board("indeed").ok == 1
    assert cycle.ended_at >= cycle.started_at


def test_run_log_records_skips_outages_and_a_missing_llm_key(tmp_path):
    daemon, _ = _make(tmp_path, summary=EvalSummary(0, 0, 4, 0, STOPPED_PROVIDERS_UNAVAILABLE))
    daemon.current_profile = lambda alert=True: (None, "no_profile")
    daemon.run_pipeline_cycle_report()
    assert [(c.skip_reason, c.ai_state) for c in _cycles(daemon)] == [(SKIP_NO_PROFILE, AI_DOWN)]

    daemon.evaluate_unprocessed = MagicMock(side_effect=ConfigurationError("no key"))
    with pytest.raises(ConfigurationError):
        daemon.run_pipeline_cycle_report()
    last = _cycles(daemon)[-1]
    assert (last.ai_state, last.error) == (AI_NO_KEY, "ConfigurationError")


def test_skip_reason_names_a_paused_profile():
    paused = SimpleNamespace(paused=True)
    assert DaemonService._skip_reason(paused, None) == SKIP_PAUSED
    assert DaemonService._skip_reason(None, "db_busy") == "db_busy"
    assert DaemonService._skip_reason(SimpleNamespace(paused=False), None) == "no_queries"


def test_a_run_log_failure_never_breaks_the_cycle(tmp_path):
    daemon, notifier = _make(tmp_path, summary=EvalSummary(0, 0, 0, 0, None))
    daemon.db.record_cycle = MagicMock(side_effect=RuntimeError("disk full"))
    assert daemon.run_pipeline_cycle_report() is None
    assert notifier.sent == []


# --- health alerts -----------------------------------------------------------------------------------


def test_every_search_failing_twice_is_alerted_once_then_recovers(tmp_path):
    scraper = FakeScraper({("Q1", "linkedin"): FAILED_LI, ("Q1", "indeed"): FAILED_INDEED})
    daemon, notifier = _make(tmp_path, scraper, [_q("Q1", ["linkedin", "indeed"])], summary=EvalSummary(0, 0, 0, 0, None))

    daemon.run_pipeline_cycle_report()
    assert notifier.sent == []  # one failed cycle is not a problem yet
    daemon.run_pipeline_cycle_report()
    assert len(notifier.sent) == 1 and "Every search failed in the last 2 runs" in notifier.sent[0]
    daemon.run_pipeline_cycle_report()
    assert len(notifier.sent) == 1  # alerted once

    scraper.outcomes[("Q1", "indeed")] = ScrapeOutcome(postings=[_posting(9)], rows=1, status=STATUS_OK)
    daemon.run_pipeline_cycle_report()
    assert notifier.sent[-1] == "✅ Searches work again."
    daemon.run_pipeline_cycle_report()
    assert len(notifier.sent) == 2


def test_an_undelivered_alert_is_tried_again_after_the_next_cycle(tmp_path):
    scraper = FakeScraper({("Q1", "indeed"): FAILED_INDEED})
    daemon, notifier = _make(tmp_path, scraper, [_q("Q1", ["indeed"])], summary=EvalSummary(0, 0, 0, 0, None),
                             notifier_result=False)
    daemon.run_pipeline_cycle_report()
    daemon.run_pipeline_cycle_report()
    assert len(notifier.sent) == 1
    notifier.result = True
    daemon.run_pipeline_cycle_report()
    assert len(notifier.sent) == 2
    daemon.run_pipeline_cycle_report()
    assert len(notifier.sent) == 2


def test_ai_outage_alert_names_the_waiting_jobs(tmp_path):
    daemon, notifier = _make(tmp_path, summary=EvalSummary(0, 0, 3, 0, STOPPED_PROVIDERS_UNAVAILABLE))
    for n in range(3):
        daemon.db.save_job(_posting(n))
    daemon.run_pipeline_cycle_report()
    daemon.run_pipeline_cycle_report()
    assert len(notifier.sent) == 1
    assert "No AI provider answered in the last 2 runs" in notifier.sent[0]
    assert "3 jobs are waiting to be scored" in notifier.sent[0]


# --- the morning message -----------------------------------------------------------------------------


def test_morning_with_nothing_waiting_sends_the_quiet_report_and_moves_the_window(tmp_path, monkeypatch):
    daemon, notifier = _digest_daemon(tmp_path, monkeypatch)
    _pending_for_digest(daemon, [3.0])
    assert daemon.run_daily_digest_cycle() == 0
    (report,) = notifier.sent
    assert report.startswith("🌙 <b>Тихий день")  # no profile: the legacy (Ukrainian) table, like the digest
    assert "за останні 24 год" in report
    marker = daemon.db.get_health_value(LAST_MORNING_KEY)
    assert marker is not None

    daemon.run_daily_digest_cycle()
    assert " з " in notifier.sent[-1].split("\n")[1]  # the second morning counts since the first message


def test_morning_quiet_report_not_delivered_keeps_the_window(tmp_path, monkeypatch):
    daemon, notifier = _digest_daemon(tmp_path, monkeypatch, results=[False])
    daemon.run_daily_digest_cycle()
    assert len(notifier.sent) == 1
    assert daemon.db.get_health_value(LAST_MORNING_KEY) is None


def test_morning_digest_carries_the_health_line(tmp_path, monkeypatch):
    daemon, notifier = _digest_daemon(tmp_path, monkeypatch)
    daemon.run_pipeline_cycle_report()  # one run-log row
    _pending_for_digest(daemon, [7.0])
    assert daemon.run_daily_digest_cycle() == 1
    (digest,) = notifier.sent
    assert "Ранковий Дайджест" in digest
    assert "📊 <b>Останні 24 год:</b> пошуків 0" in digest
    assert daemon.db.get_health_value(LAST_MORNING_KEY) is not None


def test_digest_now_with_jobs_has_no_health_line_and_keeps_the_window(tmp_path, monkeypatch):
    daemon, notifier = _digest_daemon(tmp_path, monkeypatch)
    _pending_for_digest(daemon, [7.0])
    daemon._digest_now_job()
    assert "📊" not in notifier.sent[0]
    assert daemon.db.get_health_value(LAST_MORNING_KEY) is None


def test_dry_run_sends_nothing(tmp_path, monkeypatch):
    daemon, notifier = _digest_daemon(tmp_path, monkeypatch)
    assert daemon.run_daily_digest_cycle(dry_run=True) == 0
    assert notifier.sent == [] and daemon.db.get_health_value(LAST_MORNING_KEY) is None


def test_a_downtime_gap_is_named_in_the_morning_report(tmp_path, monkeypatch):
    from src.health.records import CycleRecord

    daemon, notifier = _digest_daemon(tmp_path, monkeypatch)
    now = datetime.now(timezone.utc)
    for hours_ago in (70, 3):
        start = now - timedelta(hours=hours_ago)
        daemon.db.record_cycle(CycleRecord(started_at=start, ended_at=start + timedelta(minutes=5)))
    daemon.db.set_health_value(LAST_MORNING_KEY, utc_iso(now - timedelta(hours=72)))
    daemon.run_daily_digest_cycle()
    assert "бот не працював" in notifier.sent[0]


class _FakeSummaryLLM:
    def __init__(self, text="Most jobs needed German."):
        self.text = text
        self.calls = []

    def complete(self, messages, *, validate, request_id, kind):
        self.calls.append((messages, kind))
        return SimpleNamespace(value=validate({"summary": self.text}))


def test_quiet_report_has_the_ai_summary_from_five_scored_misses(tmp_path, monkeypatch):
    daemon, notifier = _digest_daemon(tmp_path, monkeypatch)
    llm = _FakeSummaryLLM()
    daemon._summary_llm = lambda: llm
    for n in range(5):
        _scored_miss(daemon, n, 5.0 + n / 10)
    daemon.run_daily_digest_cycle()
    assert len(llm.calls) == 1 and llm.calls[0][1] == "summary"
    assert "Most jobs needed German." in notifier.sent[0]
    assert "5.4" in notifier.sent[0]  # the closest miss is listed


def test_no_summary_call_for_fewer_than_five_misses(tmp_path, monkeypatch):
    daemon, notifier = _digest_daemon(tmp_path, monkeypatch)
    llm = _FakeSummaryLLM()
    daemon._summary_llm = lambda: llm
    for n in range(4):
        _scored_miss(daemon, n, 5.0)
    daemon.run_daily_digest_cycle()
    assert llm.calls == [] and notifier.sent[0].startswith("🌙")


def test_summary_validation_model_is_strict():
    with pytest.raises(Exception):
        MissSummaryReply.model_validate({"summary": ""})
