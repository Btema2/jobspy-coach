"""The location and language decision made in code from the facts the model extracted (design 2.4)."""
import dataclasses
import json

import pytest

from src.evaluator.schemas import JobEvaluationResult
from src.evaluator.scoring import (
    CAUSE_DEALBREAKER,
    CAUSE_LANGUAGE,
    CAUSE_LOCATION,
    CAUSE_TITLE,
    LANGUAGE_GAP,
    LANGUAGE_OK,
    LANGUAGE_STRETCH,
    LOCATION_MISMATCH,
    LOCATION_OK,
    LOCATION_UNCLEAR,
    REJECT_CAP,
    STRETCH_PENALTY,
    FitDecision,
    JobFacts,
    LanguageCheck,
    RequiredLanguage,
    ScoringPolicy,
    decide_fit,
    decide_wow,
    facts_from_job,
    facts_from_result,
    final_score,
    fit_columns,
    reject_cause,
    stored_reject_cause,
)
from src.profile.snapshot import CandidateLanguage, WorkLocations
from src.storage.models import JobPosting

LANGS = (("en", "C1"), ("de", "B1"), ("es", "native"))


def _policy(cities=(), countries=(), mode="check", langs=(), wow=8.5, digest=6.5, core_cap=8.4):
    return ScoringPolicy(
        system_prompt="P",
        wow_threshold=wow,
        digest_threshold=digest,
        core_cap=core_cap,
        work_locations=WorkLocations(tuple(cities), tuple(countries), mode),
        candidate_languages=tuple(CandidateLanguage(c, lvl) for c, lvl in langs),
    )


def _facts(mode="unknown", city=None, langs=()):
    return JobFacts(mode, city, tuple(RequiredLanguage(*item) for item in langs))


def _decide(facts, policy, location="", remote_verified=False, source_query=None):
    return decide_fit(
        facts, location=location, remote_verified=remote_verified, source_query=source_query, policy=policy
    )


# --- policy ---------------------------------------------------------------------------------------


def test_policy_defaults_extract_no_facts():
    policy = ScoringPolicy(system_prompt="P")
    assert policy.candidate_languages == () and policy.work_locations == WorkLocations()
    assert policy.extracts_facts is False
    assert _policy(langs=LANGS).extracts_facts is True
    assert _policy(cities=("Lisbon",)).extracts_facts is True
    assert _policy(countries=("any",)).extracts_facts is True
    assert _policy(mode="reject").extracts_facts is False


def test_constants():
    assert STRETCH_PENALTY == 1.0
    assert (LOCATION_OK, LOCATION_MISMATCH, LOCATION_UNCLEAR) == ("ok", "mismatch", "unclear")
    assert (LANGUAGE_OK, LANGUAGE_STRETCH, LANGUAGE_GAP) == ("ok", "stretch", "gap")
    assert (CAUSE_TITLE, CAUSE_LOCATION, CAUSE_LANGUAGE, CAUSE_DEALBREAKER) == (
        "title", "location", "language", "dealbreaker"
    )


def test_no_fit_without_facts_or_preferences():
    assert _decide(None, _policy(cities=("Lisbon",))) is None
    assert _decide(_facts("hybrid", "Lisbon"), _policy()) is None


# --- location table ---------------------------------------------------------------------------------

PT = ("portugal",)
QUERY_PT = "role=Designer;term=Designer;market=Portugal;country=portugal|indeed"


@pytest.mark.parametrize(
    "mode,city,location,verified,query,cities,countries,verdict,reason",
    [
        # remote
        ("remote", None, "Remote", False, None, (), ("any",), "ok", "remote_ok"),
        ("remote", None, "Lisbon, Portugal", False, None, (), PT, "ok", "remote_ok"),
        ("remote", None, "Remote", False, QUERY_PT, (), PT, "ok", "remote_ok"),
        ("remote", None, "Portugal", False, None, ("Lisbon",), (), "mismatch", "remote_not_wanted"),
        ("remote", None, "Munich, Germany", False, None, (), PT, "mismatch", "remote_country_outside"),
        ("remote", "Munich", "Remote", False, None, (), PT, "mismatch", "remote_country_outside"),
        ("remote", None, "Remote", False, None, (), PT, "unclear", "remote_country_unknown"),
        # hybrid / onsite
        ("hybrid", "Lisbon", "Lisbon, Portugal", False, None, (), PT, "mismatch", "onsite_not_wanted"),
        ("onsite", None, "Porto", False, None, (), ("any",), "mismatch", "onsite_not_wanted"),
        ("hybrid", "Porto", "Portugal", False, None, ("Lisbon", "Porto"), (), "ok", "city_ok"),
        ("onsite", None, "Lisbon, Lisbon, Portugal", False, None, ("Lisbon",), (), "ok", "city_ok"),
        ("hybrid", "Lisbon, Portugal", "Portugal", False, None, ("Lisbon",), (), "ok", "city_ok"),
        ("onsite", None, "Munich, Bavaria, Germany", False, None, ("Lisbon",), (), "mismatch", "city_outside"),
        ("hybrid", "Vienna", "Lisbon, Portugal", False, None, ("Lisbon",), (), "mismatch", "city_outside"),
        ("hybrid", None, "Portugal", False, None, ("Lisbon",), (), "unclear", "city_unknown"),
        ("onsite", "Remote", "Europe", False, None, ("Lisbon",), (), "unclear", "city_unknown"),
        # unknown
        ("unknown", None, "Remote", True, None, (), ("any",), "ok", "remote_ok"),
        ("unknown", None, "Germany", True, None, ("Lisbon",), PT, "mismatch", "remote_country_outside"),
        ("unknown", None, "Remote", True, None, ("Lisbon",), (), "mismatch", "remote_not_wanted"),
        ("unknown", None, "Remote", True, None, (), PT, "unclear", "remote_country_unknown"),
        ("unknown", None, "Lisbon, Portugal", False, None, ("Lisbon",), (), "ok", "unknown_city_ok"),
        ("unknown", None, "Vienna, Austria", False, None, ("Lisbon",), PT, "unclear", "unknown_city_outside"),
        ("unknown", None, "Remote", False, None, ("Lisbon",), PT, "unclear", "unknown_no_city"),
        ("unknown", None, "", False, None, ("Lisbon",), (), "unclear", "unknown_no_city"),
    ],
)
def test_location_table(mode, city, location, verified, query, cities, countries, verdict, reason):
    fit = _decide(_facts(mode, city), _policy(cities, countries), location, verified, query)
    assert (fit.location, fit.location_reason) == (verdict, reason)
    assert fit.language is None and fit.language_checks == ()


@pytest.mark.parametrize(
    "office,location,listed",
    [
        ("Cracow", "Poland", "Kraków"),
        ("Kraków", "Poland", "Krakow"),
        ("München", "Germany", "Munich"),
        (None, "München, Bayern, Deutschland", "Munich"),
        (None, "Greater Lisbon Metropolitan Area", "Lisboa"),
    ],
)
def test_city_aliases_fold_through_the_decision(office, location, listed):
    fit = _decide(_facts("hybrid", office), _policy(cities=(listed,)), location)
    assert (fit.location, fit.location_reason) == ("ok", "city_ok")


@pytest.mark.parametrize(
    "mode,office,location,cities,countries,verdict,reason",
    [
        # a listed table city never matches a job whose location names another country
        ("hybrid", None, "London, Ontario, Canada", ("London",), (), "mismatch", "city_outside"),
        ("onsite", "London", "London, Ontario, Canada", ("London",), (), "mismatch", "city_outside"),
        ("hybrid", None, "Dublin, OH", ("Dublin",), (), "mismatch", "city_outside"),
        ("unknown", None, "London, Ontario, Canada", ("London",), (), "unclear", "unknown_city_outside"),
        ("hybrid", None, "London, United Kingdom", ("London",), (), "ok", "city_ok"),
        ("hybrid", None, "London", ("London",), (), "ok", "city_ok"),  # no country named: the name decides
        # a city outside the table compares by its name only
        ("hybrid", None, "Coimbra, Portugal", ("Coimbra",), (), "ok", "city_ok"),
        ("hybrid", None, "Coimbra, Spain", ("Coimbra",), (), "ok", "city_ok"),
        # the US form "City, ST" names the USA, never the table city's country
        ("remote", None, "Dublin, OH", (), ("ireland",), "mismatch", "remote_country_outside"),
        ("remote", None, "Dublin, Ireland", (), ("ireland",), "ok", "remote_ok"),
    ],
)
def test_city_matching_respects_the_country_the_location_names(mode, office, location, cities, countries, verdict, reason):
    fit = _decide(_facts(mode, office), _policy(cities, countries), location)
    assert (fit.location, fit.location_reason) == (verdict, reason)


LISTED = ("Berlin", "Munich", "London")


@pytest.mark.parametrize(
    "mode,office,location,verdict,reason",
    [
        # the office city names its own country: the job location's country is about another place
        ("hybrid", "Munich, Germany", "United States", "ok", "city_ok"),
        ("onsite", "Munich, Germany", "Berlin, Germany", "ok", "city_ok"),
        # a bare office city has no country of its own; the location's country belongs to another city
        ("hybrid", "London", "Dublin, County Dublin, Ireland", "ok", "city_ok"),
        # the location names the same city: its country is the office city's
        ("hybrid", "London", "London, Ontario, Canada", "mismatch", "city_outside"),
        ("hybrid", "München", "Munich, Bavaria, Germany", "ok", "city_ok"),
        # the office city's own country wins
        ("onsite", "London, Ontario, Canada", None, "mismatch", "city_outside"),
        ("onsite", "London, Ontario, Canada", "Remote", "mismatch", "city_outside"),
        ("hybrid", "London, Ontario, Canada", "London, United Kingdom", "mismatch", "city_outside"),
        # the city comes from the job location: the location's country decides
        ("hybrid", None, "London, Ontario, Canada", "mismatch", "city_outside"),
        ("hybrid", "Remote", "London, Ontario, Canada", "mismatch", "city_outside"),
    ],
)
def test_city_matching_reads_the_country_of_the_text_the_city_came_from(mode, office, location, verdict, reason):
    fit = _decide(_facts(mode, office), _policy(LISTED), location)
    assert (fit.location, fit.location_reason) == (verdict, reason)


@pytest.mark.parametrize(
    "location,mode,reject,check",
    [
        ("Vienna, Austria", "check", False, True),
        ("Vienna, Austria", "reject", True, False),
        ("Lisbon, Portugal", "reject", False, False),
    ],
)
def test_unclear_follows_unknown_mode(location, mode, reject, check):
    fit = _decide(_facts("unknown"), _policy(cities=("Lisbon",), mode=mode), location)
    assert (fit.reject, fit.check_location, fit.stretch) == (reject, check, False)


def test_mismatch_rejects_in_both_modes():
    for mode in ("check", "reject"):
        fit = _decide(_facts("onsite"), _policy(cities=("Lisbon",), mode=mode), "Munich, Germany")
        assert fit.reject is True and fit.check_location is False


# --- languages ----------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "required,verdict,checks",
    [
        ((), "ok", ()),
        ((("en", "B2"),), "ok", (("en", "B2", "C1", "ok"),)),
        ((("en", "C1"),), "ok", (("en", "C1", "C1", "ok"),)),
        ((("de", "B2"),), "stretch", (("de", "B2", "B1", "stretch"),)),
        ((("de", "C1"),), "gap", (("de", "C1", "B1", "gap"),)),
        ((("fr", "B1"),), "gap", (("fr", "B1", None, "gap"),)),
        ((("fr", None),), "gap", (("fr", None, None, "gap"),)),
        ((("de", None),), "ok", (("de", None, "B1", "ok"),)),
        ((("fr", "C2", False),), "ok", ()),
        ((("es", "C2"),), "ok", (("es", "C2", "native", "ok"),)),
        ((("es", "native"),), "ok", (("es", "native", "native", "ok"),)),
        (
            (("en", "B2"), ("de", "B2"), ("fr", "A1"), ("es", "C1")),
            "gap",
            (("en", "B2", "C1", "ok"), ("de", "B2", "B1", "stretch"), ("fr", "A1", None, "gap"),
             ("es", "C1", "native", "ok")),
        ),
        ((("en", "C2"), ("de", "B2")), "stretch", (("en", "C2", "C1", "stretch"), ("de", "B2", "B1", "stretch"))),
    ],
)
def test_language_verdicts(required, verdict, checks):
    fit = _decide(_facts("remote", langs=required), _policy(langs=LANGS))
    assert fit.language == verdict
    assert fit.language_checks == tuple(LanguageCheck(*c) for c in checks)
    assert fit.location is None and fit.location_reason is None
    assert fit.reject is (verdict == "gap")
    assert fit.stretch is (verdict == "stretch")
    assert fit.check_location is False


def test_native_vs_c2():
    fit = _decide(_facts(langs=(("en", "native"),)), _policy(langs=(("en", "C2"),)))
    assert fit.language == "stretch"


def test_gap_and_failing_codes():
    fit = _decide(
        _facts(langs=(("en", "B2"), ("de", "B2"), ("fr", "A1"))), _policy(langs=LANGS)
    )
    assert fit.gap_codes == ("fr",)
    assert fit.failing_codes == ("de", "fr")


def test_both_preferences_decided_together():
    fit = _decide(
        _facts("hybrid", "Porto", (("de", "B2"),)), _policy(cities=("Porto",), langs=LANGS), "Porto, Portugal"
    )
    assert (fit.location, fit.language, fit.reject, fit.stretch) == ("ok", "stretch", False, True)


# --- score effects ------------------------------------------------------------------------------------


def _fit(location=None, language=None, reject=False, check=False, stretch=False):
    return FitDecision(location, None, language, (), reject, check, stretch)


def _score(raw, fit=None, policy=None, **kwargs):
    flags = dict(hard_reject=False, bonus_flag=False, is_core_role=True, title_reason=None)
    flags.update(kwargs)
    return final_score(raw, policy=policy or _policy(cities=("Lisbon",)), fit=fit, **flags)


def test_fit_none_changes_nothing():
    policy = _policy(cities=("Lisbon",))
    for raw in (1.0, 2.0, 5.55, 8.4, 9.0, 10.0):
        for core in (True, False):
            assert _score(raw, None, policy, is_core_role=core) == final_score(
                raw, hard_reject=False, bonus_flag=False, is_core_role=core, title_reason=None, policy=policy
            )
    assert decide_wow(9.0, hard_reject=False, is_core_role=True, policy=policy, fit=None) is True


def test_reject_caps_at_reject_cap():
    assert _score(9.5, _fit(reject=True)) == REJECT_CAP
    assert _score(1.5, _fit(reject=True)) == 1.5


def test_stretch_penalty_floor_and_rounding():
    assert _score(8.0, _fit(stretch=True)) == 7.0
    assert _score(1.5, _fit(stretch=True)) == 1.0
    assert _score(7.26, _fit(stretch=True)) == 6.3
    assert _score(7.0, _fit(stretch=True), _policy(cities=("x",)), bonus_flag=True) == 6.0  # bonus off
    bonus_policy = dataclasses.replace(_policy(cities=("x",)), bonus_enabled=True)
    assert _score(7.0, _fit(stretch=True), bonus_policy, bonus_flag=True) == 7.5


def test_stretch_and_check_never_wow_even_with_raw_10():
    policy = _policy(cities=("Lisbon",))
    for fit in (_fit(stretch=True), _fit(check=True)):
        score = _score(10.0, fit, policy)
        assert score == 8.4
        assert decide_wow(score, hard_reject=False, is_core_role=True, policy=policy, fit=fit) is False
        assert decide_wow(9.9, hard_reject=False, is_core_role=True, policy=policy, fit=fit) is False
    assert decide_wow(9.9, hard_reject=False, is_core_role=True, policy=policy, fit=_fit(reject=True)) is False
    assert decide_wow(9.9, hard_reject=False, is_core_role=True, policy=policy, fit=_fit("ok", "ok")) is True


def test_fit_cap_follows_the_threshold_without_core_cap():
    policy = _policy(cities=("Lisbon",), wow=8.25, digest=6.75, core_cap=None)
    assert _score(9.0, _fit(check=True), policy, is_core_role=False) == 8.15
    assert _score(9.0, None, policy, is_core_role=False) == 9.0


def test_core_cap_and_fit_cap_lowest_wins():
    policy = _policy(cities=("Lisbon",), core_cap=8.4)
    assert _score(9.0, _fit(check=True), policy, is_core_role=False) == 8.4
    assert _score(9.0, _fit(stretch=True), policy, is_core_role=False) == 8.0
    assert _score(10.0, _fit(stretch=True), policy, is_core_role=False) == 8.4
    low_core = _policy(cities=("Lisbon",), core_cap=7.9, wow=8.5)
    assert _score(10.0, _fit(check=True), low_core, is_core_role=False) == 7.9


def test_title_rule_and_model_reject_with_fit():
    assert _score(9.0, _fit(stretch=True), title_reason="EXCLUDED: x") == 1.0
    assert _score(9.0, _fit(reject=True), title_reason="EXCLUDED: x") == 2.0
    assert _score(9.0, _fit(reject=True), hard_reject=True) == 2.0
    assert _score(9.0, _fit(check=True), hard_reject=True) == 2.0


# --- reject cause -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "hard,raw,title,fit,expected",
    [
        (False, 9.0, None, None, None),
        (True, 9.0, None, None, "dealbreaker"),
        (False, 2.0, None, None, "dealbreaker"),
        (False, 2.1, None, None, None),
        (False, 9.0, "EXCLUDED: x", None, "title"),
        (True, 9.0, "EXCLUDED: x", FitDecision("mismatch", "city_outside", None, (), True, False, False), "title"),
        (True, 9.0, None, FitDecision("mismatch", "city_outside", None, (), True, False, False), "location"),
        (False, 9.0, None, FitDecision("unclear", "city_unknown", None, (), True, False, False), "location"),
        (False, 9.0, None, FitDecision("mismatch", "city_outside", "gap", (), True, False, False), "location"),
        (True, 9.0, None, FitDecision("ok", "city_ok", "gap", (), True, False, False), "language"),
        (False, 9.0, None, FitDecision(None, None, "gap", (), True, False, False), "language"),
        (False, 9.0, None, FitDecision(None, None, "stretch", (), False, False, True), None),
        (False, 9.0, None, FitDecision("unclear", "city_unknown", None, (), False, True, False), None),
        (True, 9.0, None, FitDecision("ok", "city_ok", "ok", (), False, False, False), "dealbreaker"),
    ],
)
def test_reject_cause(hard, raw, title, fit, expected):
    assert reject_cause(hard_reject=hard, raw=raw, title_reason=title, fit=fit) == expected


def _job(**kwargs):
    base = dict(dedup_hash="h", site="linkedin", job_url="u", title="T", company="C", location="L", description="D")
    base.update(kwargs)
    return JobPosting(**base)


@pytest.mark.parametrize(
    "fields,expected",
    [
        (dict(eval_reject_cause="location", eval_work_mode="hybrid"), "location"),
        (dict(eval_reject_cause="title"), "title"),
        (dict(eval_work_mode="remote", eval_score=1.5, eval_raw_score=6.0, eval_hard_reject=False), None),
        (dict(eval_hard_reject=True, eval_raw_score=8.0, eval_score=2.0), "dealbreaker"),
        (dict(eval_hard_reject=False, eval_raw_score=1.5, eval_score=1.5), "dealbreaker"),
        (dict(eval_hard_reject=False, eval_raw_score=8.0, eval_score=2.0), "title"),
        (dict(eval_hard_reject=None, eval_raw_score=None, eval_score=2.0), "title"),
        (dict(eval_hard_reject=False, eval_raw_score=8.0, eval_score=7.0), None),
        (dict(), None),
    ],
)
def test_stored_reject_cause(fields, expected):
    assert stored_reject_cause(_job(**fields)) == expected


# --- facts and columns --------------------------------------------------------------------------------


def test_facts_from_result():
    answer = {
        "score": 7, "summary": "A short summary here.", "reasoning": "r", "work_mode": "sideways",
        "office_city": "Lisbon",
        "required_languages": [{"code": "English", "level": "C1", "quote": "fluent English"},
                               {"code": "de", "level": None, "required": False}],
    }
    facts = facts_from_result(JobEvaluationResult.model_validate(answer))
    assert facts == JobFacts(
        "unknown", "Lisbon",
        (RequiredLanguage("en", "C1", True, "fluent English"), RequiredLanguage("de", None, False, "")),
    )
    # an explicit null is the model saying it does not know: read as "unknown", the other facts are kept
    assert facts_from_result(JobEvaluationResult.model_validate({**answer, "work_mode": None})) == facts
    assert facts_from_result(JobEvaluationResult.model_validate({**answer, "work_mode": 7})) == facts
    # no work mode key at all: the answer carries no facts (never read as "unknown" with no languages)
    del answer["work_mode"]
    assert facts_from_result(JobEvaluationResult.model_validate(answer)) is None
    built = JobEvaluationResult(score=7, summary="A short summary here.", reasoning="r", office_city="Lisbon")
    assert facts_from_result(built) is None
    built.work_mode = None  # set by the pipeline later: still not an answer that reported a work mode
    assert facts_from_result(built) is None


def test_facts_missing_fit():
    from src.evaluator.scoring import REASON_FACTS_MISSING, facts_missing_fit

    assert REASON_FACTS_MISSING == "facts_missing"
    assert facts_missing_fit(_policy()) is None
    for mode in ("check", "reject"):
        fit = facts_missing_fit(_policy(cities=("Lisbon",), mode=mode, langs=LANGS))
        assert fit == FitDecision(LOCATION_UNCLEAR, REASON_FACTS_MISSING, None, (), False, True, False)
        assert fit.location_rejects is False
    # with only languages set there is no location verdict, but the reason still marks the missing facts
    only_languages = facts_missing_fit(_policy(langs=LANGS))
    assert only_languages == FitDecision(None, REASON_FACTS_MISSING, None, (), False, True, False)
    assert fit_columns(only_languages) == {
        "eval_location_verdict": None, "eval_location_reason": REASON_FACTS_MISSING,
        "eval_language_verdict": None, "eval_language_checks": None,
    }
    policy = _policy(cities=("Lisbon",), mode="reject", core_cap=None)
    fit = facts_missing_fit(policy)
    assert final_score(9.5, hard_reject=False, bonus_flag=False, is_core_role=True, title_reason=None,
                       policy=policy, fit=fit) == 8.4
    assert not decide_wow(8.4, hard_reject=False, is_core_role=True, policy=policy, fit=fit)
    assert reject_cause(hard_reject=False, raw=9.5, title_reason=None, fit=fit) is None
    assert reject_cause(hard_reject=True, raw=9.5, title_reason=None, fit=fit) == CAUSE_DEALBREAKER


def test_stored_fit():
    from src.evaluator.scoring import REASON_FACTS_MISSING, facts_missing_fit, stored_fit

    located = _policy(cities=("Lisbon",), mode="reject", langs=LANGS)
    with_facts = _job(eval_work_mode="hybrid", eval_office_city="Porto", eval_required_languages=[],
                      location="Porto, Portugal")
    assert stored_fit(with_facts, located) == _decide(_facts("hybrid", "Porto"), located, "Porto, Portugal")
    # a fact-mode answer that reported no work mode: no facts, the reason marks it; it stays below WOW
    missing = _job(eval_location_verdict="unclear", eval_location_reason=REASON_FACTS_MISSING)
    assert stored_fit(missing, located) == facts_missing_fit(located)
    languages_only = _policy(langs=LANGS)
    assert stored_fit(missing, languages_only) == FitDecision(None, REASON_FACTS_MISSING, None, (), False, True, False)
    assert stored_fit(_job(eval_location_reason=REASON_FACTS_MISSING), located) == facts_missing_fit(located)
    assert stored_fit(missing, _policy()) is None  # both preferences cleared: no fit, as for any row
    assert stored_fit(_job(), located) is None  # an older row without facts
    assert stored_fit(with_facts, _policy()) is None


@pytest.mark.parametrize(
    "fields, expected",
    [
        (dict(eval_work_mode="unknown", eval_office_city="Hamburg", location="Berlin, Germany",
              eval_location_reason="unknown_city_ok"), "Berlin"),
        (dict(eval_work_mode="unknown", eval_office_city="Berlin", location="Hamburg, Germany",
              eval_location_reason="unknown_city_outside"), "Hamburg"),
        (dict(eval_work_mode="remote", eval_office_city="Lisbon", location="Remote, Germany",
              eval_location_reason="remote_country_outside"), "Germany"),
        # unknown on a board-verified remote job was decided as remote: the remote country shows
        (dict(eval_work_mode="unknown", eval_office_city="Lisbon", location="Remote, Germany",
              eval_location_reason="remote_country_outside"), "Germany"),
        (dict(eval_work_mode="onsite", eval_office_city="Munich, Germany", location="United States",
              eval_location_reason="city_ok"), "Munich"),
        # no facts: the job's city
        (dict(eval_work_mode=None, eval_office_city=None, location="Munich, Bavaria, Germany",
              eval_location_reason="facts_missing"), "Munich"),
    ],
)
def test_fit_place_is_the_place_the_decision_read(fields, expected):
    from src.evaluator.scoring import fit_place

    assert fit_place(_job(**fields)) == expected


def test_facts_from_job():
    assert facts_from_job(_job()) is None
    job = _job(
        eval_work_mode="hybrid", eval_office_city="Porto",
        eval_required_languages=[{"code": "en", "level": "B2", "required": True, "quote": "q"}, "junk",
                                 {"code": "Klingon"}, {"code": "es", "level": "native"}],
    )
    assert facts_from_job(job) == JobFacts(
        "hybrid", "Porto", (RequiredLanguage("en", "B2", True, "q"), RequiredLanguage("es", "native", True, ""))
    )
    damaged = _job(eval_work_mode="sideways", eval_required_languages="not a list")
    assert facts_from_job(damaged) == JobFacts("unknown", None, ())


def test_fit_columns():
    assert fit_columns(None) == {
        "eval_location_verdict": None, "eval_location_reason": None, "eval_language_verdict": None,
        "eval_language_checks": None,
    }
    fit = _decide(
        _facts("hybrid", "Porto", (("de", "B2"),)), _policy(cities=("Porto",), langs=LANGS), "Porto, Portugal"
    )
    columns = fit_columns(fit)
    assert columns == {
        "eval_location_verdict": "ok", "eval_location_reason": "city_ok", "eval_language_verdict": "stretch",
        "eval_language_checks": [{"code": "de", "need": "B2", "have": "B1", "verdict": "stretch"}],
    }
    json.dumps(columns)
    location_only = fit_columns(_decide(_facts("remote"), _policy(countries=("any",)), "Remote"))
    assert location_only["eval_language_verdict"] is None and location_only["eval_language_checks"] is None


@pytest.mark.parametrize(
    "first",
    ["src.profile.preferences", "src.evaluator.schemas", "src.evaluator.scoring", "src.evaluator.rubric",
     "src.profile.snapshot", "src.evaluator.places", "src.i18n", "src.notifier.templates", "src.bot.commands",
     "src.bot.translator", "src.bot.interview", "src.bot.conversation", "src.cli"],
)
def test_no_import_cycle_whatever_is_imported_first(first):
    """``preferences`` imports ``src.evaluator.places`` (running the evaluator package), and the evaluator
    modules use ``preferences``: a fresh interpreter must import them in any order."""
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    code = (
        f"import {first}; import src.evaluator.scoring, src.evaluator.rubric, src.profile.compiler, "
        "src.notifier.templates, src.bot.translator, src.bot.interview, src.bot.commands"
    )
    done = subprocess.run([sys.executable, "-c", code], cwd=root, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr[-500:]
