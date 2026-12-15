"""The daemon stores the facts and verdicts of fact mode and hands them to the WOW alert."""
from typing import Dict, List

import pytest

from src.evaluator.chain import ProviderChainEvaluator
from src.profile.ops import ReplaceProfile, apply_changes
from src.profile.snapshot import CandidateLanguage, ProfileFields, ProfileSnapshot, WorkLocations
from src.scheduler.daemon import DaemonService
from src.storage.models import JobPosting
from tests.test_daemon_profile import FakeScraper, ScriptedProvider, _answer, _make, _pinned, _settings


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


ANSWERS: Dict[str, dict] = {
    "Lisbon Designer": _answer(
        9.5, is_core_role=True, work_mode="hybrid", office_city="Lisbon",
        required_languages=[{"code": "en", "level": "C1", "quote": "C1 English"}],
    ),
    "Munich Designer": _answer(9.5, is_core_role=True, work_mode="onsite", office_city="München"),
    "Unclear Designer": _answer(9.5, is_core_role=True, work_mode="unknown"),
    "German Designer": _answer(
        9.5, is_core_role=True, work_mode="hybrid", office_city="Porto",
        required_languages=[{"code": "German", "level": "B2"}],
    ),
    "Spanish Designer": _answer(9.5, is_core_role=True, work_mode="remote",
                                required_languages=[{"code": "es", "level": "C1"}]),
    "Dealbreaker Designer": _answer(9.0, is_core_role=True, hard_reject=True, work_mode="remote"),
    "Silent Designer": _answer(9.5, is_core_role=True, office_city="Munich",
                               required_languages=[{"code": "de", "level": "C2"}]),  # no work mode at all
}


def _daemon(tmp_path, **fields) -> DaemonService:
    provider = ScriptedProvider(lambda title: ANSWERS[title])
    daemon = _make(tmp_path, FakeScraper(), ProviderChainEvaluator([provider]))
    daemon.settings = _settings()
    alerted: List[dict] = []

    def alert(job, lang=None):
        alerted.append({k: v for k, v in vars(job).items() if k.startswith("eval_")})
        return True

    daemon.notifier.send_wow_alert.side_effect = alert
    daemon.alerted = alerted  # type: ignore[attr-defined]
    fields.setdefault("persona", "<PERSONA>")
    fields.setdefault("core_role_definition", "<CORE>")
    snapshot = ProfileSnapshot(ProfileFields(**fields), pinned_queries=(_pinned("Q-1"),))
    apply_changes(daemon.profile_store, [ReplaceProfile(snapshot)], label="p", expected_version=0)
    return daemon


def _save(daemon: DaemonService, n: int, title: str, location: str) -> int:
    return daemon.db.save_job(
        JobPosting(
            dedup_hash=f"h{n}", site="linkedin", job_url=f"https://example.test/{n}", title=title,
            company="Example Co", location=location,
            description="A design role description that is long enough to be meaningful.",
        )
    )[0]


def test_location_preferences_decide_and_store(tmp_path):
    daemon = _daemon(tmp_path, work_locations=WorkLocations(("Lisbon",), ("portugal",), "check"))
    lisbon = _save(daemon, 1, "Lisbon Designer", "Lisbon, Portugal")
    munich = _save(daemon, 2, "Munich Designer", "Munich, Germany")
    unclear = _save(daemon, 3, "Unclear Designer", "Remote")

    evaluated, wow = daemon.evaluate_unprocessed().as_tuple()

    assert (evaluated, wow) == (3, 1)
    ok = daemon.db.get_job_by_id(lisbon)
    assert ok.notification_status == "instant_sent" and ok.eval_score == 9.5
    assert (ok.eval_work_mode, ok.eval_office_city) == ("hybrid", "Lisbon")
    assert (ok.eval_location_verdict, ok.eval_location_reason) == ("ok", "city_ok")
    assert ok.eval_required_languages == [{"code": "en", "level": "C1", "required": True, "quote": "C1 English"}]
    assert ok.eval_language_verdict is None and ok.eval_language_checks == []
    assert ok.eval_reject_cause is None

    rejected = daemon.db.get_job_by_id(munich)
    assert rejected.eval_score == 2.0 and rejected.notification_status == "dismissed"
    assert (rejected.eval_location_verdict, rejected.eval_location_reason) == ("mismatch", "city_outside")
    assert rejected.eval_reject_cause == "location" and rejected.eval_raw_score == 9.5

    checked = daemon.db.get_job_by_id(unclear)
    assert checked.eval_score == 8.4 and checked.notification_status == "pending" and not checked.eval_is_wow
    assert (checked.eval_location_verdict, checked.eval_location_reason) == ("unclear", "unknown_no_city")
    assert checked.eval_work_mode == "unknown"

    [fields] = daemon.alerted
    assert fields["eval_work_mode"] == "hybrid" and fields["eval_office_city"] == "Lisbon"
    assert fields["eval_location_verdict"] == "ok" and fields["eval_location_reason"] == "city_ok"
    assert fields["eval_required_languages"] == [
        {"code": "en", "level": "C1", "required": True, "quote": "C1 English"}
    ]
    assert fields["eval_language_verdict"] is None and fields["eval_language_checks"] == []
    assert fields["eval_reject_cause"] is None


def test_language_stretch_and_gap_never_alert(tmp_path):
    daemon = _daemon(tmp_path, candidate_languages=(CandidateLanguage("en", "C1"), CandidateLanguage("de", "B1")))
    stretch = _save(daemon, 1, "German Designer", "Porto, Portugal")
    gap = _save(daemon, 2, "Spanish Designer", "Remote")
    fine = _save(daemon, 3, "Lisbon Designer", "Lisbon, Portugal")

    evaluated, wow = daemon.evaluate_unprocessed().as_tuple()

    assert (evaluated, wow) == (3, 1)
    s = daemon.db.get_job_by_id(stretch)
    assert s.eval_score == 8.4 and s.notification_status == "pending" and not s.eval_is_wow
    assert s.eval_language_verdict == "stretch"
    assert s.eval_language_checks == [{"code": "de", "need": "B2", "have": "B1", "verdict": "stretch"}]
    assert s.eval_location_verdict is None and s.eval_reject_cause is None
    g = daemon.db.get_job_by_id(gap)
    assert g.eval_score == 2.0 and g.notification_status == "dismissed" and g.eval_reject_cause == "language"
    assert g.eval_language_checks == [{"code": "es", "need": "C1", "have": None, "verdict": "gap"}]
    [fields] = daemon.alerted
    assert fields["eval_language_verdict"] == "ok"
    assert fields["eval_language_checks"] == [{"code": "en", "need": "C1", "have": "C1", "verdict": "ok"}]


def test_without_preferences_no_facts_are_stored_but_the_cause_is(tmp_path):
    daemon = _daemon(tmp_path)
    fine = _save(daemon, 1, "Lisbon Designer", "Lisbon, Portugal")
    hard = _save(daemon, 2, "Dealbreaker Designer", "Remote")

    evaluated, wow = daemon.evaluate_unprocessed().as_tuple()

    assert (evaluated, wow) == (2, 1)
    f = daemon.db.get_job_by_id(fine)
    assert f.eval_work_mode is None and f.eval_office_city is None and f.eval_required_languages == []
    assert f.eval_location_verdict is None and f.eval_reject_cause is None
    h = daemon.db.get_job_by_id(hard)
    assert h.eval_reject_cause == "dealbreaker" and h.eval_work_mode is None
    [fields] = daemon.alerted
    assert fields["eval_work_mode"] is None and fields["eval_required_languages"] == []


class FitChain:
    """Chain double whose result carries a fit that blocks WOW at a WOW-level score."""

    def evaluate_job(self, job, policy=None):
        from src.evaluator.schemas import JobEvaluationResult
        from src.evaluator.scoring import FitDecision

        result = JobEvaluationResult(score=9.5, summary="A sufficiently long summary.", reasoning="r",
                                     is_core_role=True)
        result.fit = FitDecision("unclear", "city_unknown", None, (), False, True, False)
        return result


def test_decide_wow_receives_the_fit(tmp_path):
    daemon = _make(tmp_path, FakeScraper(), FitChain())
    daemon.settings = _settings()
    snapshot = ProfileSnapshot(ProfileFields(persona="<P>", core_role_definition="<CORE>"),
                               pinned_queries=(_pinned("Q-1"),))
    apply_changes(daemon.profile_store, [ReplaceProfile(snapshot)], label="p", expected_version=0)
    job_id = _save(daemon, 1, "Any Designer", "Remote")

    assert daemon.evaluate_unprocessed().as_tuple() == (1, 0)
    daemon.notifier.send_wow_alert.assert_not_called()
    assert daemon.db.get_job_by_id(job_id).notification_status == "pending"


@pytest.mark.parametrize("unknown_mode", ["check", "reject"])
def test_an_answer_without_facts_stores_none_and_is_never_rejected(tmp_path, unknown_mode):
    daemon = _daemon(tmp_path, work_locations=WorkLocations(("Lisbon",), ("portugal",), unknown_mode),
                     candidate_languages=(CandidateLanguage("en", "C1"),))
    silent = _save(daemon, 1, "Silent Designer", "Munich, Germany")

    assert daemon.evaluate_unprocessed().as_tuple() == (1, 0)
    row = daemon.db.get_job_by_id(silent)
    assert row.eval_score == 8.4 and row.notification_status == "pending" and not row.eval_is_wow
    assert (row.eval_work_mode, row.eval_office_city, row.eval_required_languages) == (None, None, [])
    assert (row.eval_location_verdict, row.eval_location_reason) == ("unclear", "facts_missing")
    assert row.eval_language_verdict is None and row.eval_reject_cause is None
    with daemon.db._get_connection() as conn:
        raw = conn.execute(
            "SELECT eval_work_mode, eval_office_city, eval_required_languages FROM jobs WHERE id = ?", (silent,)
        ).fetchone()
    assert tuple(raw) == (None, None, None)


def test_an_answer_without_facts_under_languages_only_is_marked_and_stays_below_wow(tmp_path):
    """Only languages set: no location verdict, but the stored reason marks the missing facts, so a later
    re-score under the same profile keeps the job below WOW instead of releasing it."""
    from src.profile.requeue import rebucket_evaluated

    daemon = _daemon(tmp_path, candidate_languages=(CandidateLanguage("en", "C1"),))
    silent = _save(daemon, 1, "Silent Designer", "Munich, Germany")

    assert daemon.evaluate_unprocessed().as_tuple() == (1, 0)
    row = daemon.db.get_job_by_id(silent)
    assert row.eval_score == 8.4 and row.notification_status == "pending" and not row.eval_is_wow
    assert (row.eval_location_verdict, row.eval_location_reason) == (None, "facts_missing")
    assert row.eval_language_verdict is None and row.eval_reject_cause is None

    profile, _ = daemon.current_profile(alert=False)
    result = rebucket_evaluated(daemon.db, profile.scoring)
    assert (result.changed, result.details_updated, result.to_digest) == (0, 0, 0)
    assert daemon.db.get_job_by_id(silent).eval_score == 8.4
