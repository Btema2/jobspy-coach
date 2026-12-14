import pytest
from pydantic import ValidationError

from src.evaluator.schemas import JobEvaluationResult

BASE = {
    "score": 7.0,
    "summary": "Коротке резюме вакансії для кандидата.",
    "reasoning": "Reasonable fit.",
}


def test_is_wow_is_optional_and_defaults_false():
    result = JobEvaluationResult.model_validate(BASE)
    assert result.is_wow is False


def test_is_wow_can_still_be_provided():
    result = JobEvaluationResult.model_validate({**BASE, "is_wow": True})
    assert result.is_wow is True


@pytest.mark.parametrize(
    "raw,expected",
    [(0, 1.0), (0.0, 1.0), (-3, 1.0), (11, 10.0), (10.1, 10.0), (100, 10.0), (5.5, 5.5), (1, 1.0), (10, 10.0)],
)
def test_score_is_clamped_not_rejected(raw, expected):
    assert JobEvaluationResult.model_validate({**BASE, "score": raw}).score == expected


def test_score_numeric_string_is_accepted_and_clamped():
    assert JobEvaluationResult.model_validate({**BASE, "score": "12"}).score == 10.0


@pytest.mark.parametrize("bad", ["high", None, [], {}, "nan"])
def test_non_numeric_score_is_still_invalid(bad):
    with pytest.raises(ValidationError):
        JobEvaluationResult.model_validate({**BASE, "score": bad})


def test_missing_score_is_invalid():
    data = {k: v for k, v in BASE.items() if k != "score"}
    with pytest.raises(ValidationError):
        JobEvaluationResult.model_validate(data)


def test_generic_flags_default_false():
    result = JobEvaluationResult.model_validate(BASE)
    assert result.hard_reject is False
    assert result.matches_bonus_criteria is False
    assert result.is_core_role is False


def test_generic_flags_can_be_set():
    result = JobEvaluationResult.model_validate(
        {**BASE, "hard_reject": True, "matches_bonus_criteria": True, "is_core_role": True}
    )
    assert result.hard_reject and result.matches_bonus_criteria and result.is_core_role


def test_eval_model_assignable_after_validation():
    result = JobEvaluationResult.model_validate(BASE)
    assert result.eval_model is None
    result.eval_model = "some/model"
    assert result.eval_model == "some/model"


def test_old_keys_accepted():
    data = {k: v for k, v in BASE.items() if k != "summary"}
    data.update({"summary_uk": "Старий ключ резюме вакансії.", "role_is_direct_coaching": True})
    result = JobEvaluationResult.model_validate(data)
    assert result.summary == "Старий ключ резюме вакансії."
    assert result.is_core_role is True


def test_new_key_wins_when_both_present():
    result = JobEvaluationResult.model_validate(
        {
            **BASE,
            "summary": "Нове резюме вакансії тут.",
            "summary_uk": "Старе резюме вакансії тут.",
            "is_core_role": False,
            "role_is_direct_coaching": True,
        }
    )
    assert result.summary == "Нове резюме вакансії тут."
    assert result.is_core_role is False


# --- extracted facts (fact mode) and pipeline fields ---------------------------------------------


def test_old_answer_without_facts_parses_unchanged():
    result = JobEvaluationResult.model_validate(BASE)
    assert result.work_mode is None and result.office_city is None
    assert result.required_languages == []
    assert result.location_verdict is None and result.location_reason is None
    assert result.language_verdict is None and result.language_checks == []
    assert result.reject_cause is None and result.fit is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("remote", "remote"), ("Hybrid", "hybrid"), ("onsite", "onsite"), ("unknown", "unknown"),
        ("on-site", "onsite"), ("On site", "onsite"), ("office", "onsite"), ("in office", "onsite"),
        ("fully remote", "remote"), (" REMOTE ", "remote"), ("flexible", "unknown"), ("", "unknown"),
        (3, "unknown"), (["remote"], "unknown"), ({"mode": "remote"}, "unknown"), (True, "unknown"),
        (None, None),
    ],
)
def test_work_mode_is_lenient(raw, expected):
    assert JobEvaluationResult.model_validate({**BASE, "work_mode": raw}).work_mode == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("Lisbon", "Lisbon"), ("  Porto  ", "Porto"), ("Munich\x00‮", "Munich"), ("Vienna\n Austria", "Vienna Austria"),
        ("", None), ("   ", None), (None, None), (12, None), (["Lisbon"], None), ({"city": "Lisbon"}, None),
        ("null", None), ("None", None), ("N/A", None), ("unknown", None), ("not specified", None),
        ("x" * 120, "x" * 80),
    ],
)
def test_office_city_is_lenient(raw, expected):
    assert JobEvaluationResult.model_validate({**BASE, "office_city": raw}).office_city == expected


def test_required_languages_parse_and_normalise():
    result = JobEvaluationResult.model_validate({
        **BASE,
        "required_languages": [
            {"code": "EN", "level": "c1", "required": True, "quote": "Fluent English (C1)"},
            {"code": "German", "level": "fluent", "required": "no", "quote": "German is a plus"},
            {"code": " es ", "level": "Native", "quote": "Spanish native speaker"},
            {"code": "fr", "level": "C1/C2", "required": "yes"},
            {"code": "de", "level": "pretty good"},
            {"code": "en", "level": None, "required": "false", "quote": 42},
        ],
    })
    got = [(f.code, f.level, f.required, f.quote) for f in result.required_languages]
    assert got == [
        ("en", "C1", True, "Fluent English (C1)"),
        ("de", "B2", False, "German is a plus"),
        ("es", "native", True, "Spanish native speaker"),
        ("fr", "C1", True, ""),
        ("de", None, True, ""),
        ("en", None, False, ""),
    ]


@pytest.mark.parametrize(
    "item",
    [
        {"code": "Klingon", "level": "C1"},
        {"code": "eng", "level": "C1"},
        {"code": "", "level": "B2"},
        {"code": None, "level": "B2"},
        {"code": 7},
        {"level": "B2"},
        "en C1",
        None,
        ["en", "C1"],
    ],
)
def test_bad_language_items_are_dropped_not_fatal(item):
    result = JobEvaluationResult.model_validate(
        {**BASE, "required_languages": [item, {"code": "pt", "level": "B1"}]}
    )
    assert [(f.code, f.level) for f in result.required_languages] == [("pt", "B1")]


@pytest.mark.parametrize("raw", ["en C1", None, 5, {"code": "en"}, True])
def test_required_languages_non_list_becomes_empty(raw):
    assert JobEvaluationResult.model_validate({**BASE, "required_languages": raw}).required_languages == []


def test_language_quote_and_required_edge_cases():
    result = JobEvaluationResult.model_validate({
        **BASE,
        "required_languages": [
            {"code": "en", "level": "B2", "required": 0, "quote": "q" * 200},
            {"code": "de", "level": "B2", "required": "No ", "quote": "a\x07b"},
            {"code": "fr", "level": "B2", "required": "False"},
            {"code": "es", "level": 4},
        ],
    })
    first, second, third, fourth = result.required_languages
    assert first.required is True and first.quote == "q" * 80
    assert second.required is False and second.quote == "ab"
    assert third.required is False
    assert fourth.level is None


def test_pipeline_fields_never_fail_validation():
    result = JobEvaluationResult.model_validate({
        **BASE,
        "location_verdict": ["ok"],
        "location_reason": 5,
        "language_verdict": {"x": 1},
        "language_checks": "all fine",
        "reject_cause": 3,
        "fit": "whatever",
    })
    assert result.score == 7.0
    assert result.language_checks == []


def test_fit_is_excluded_from_dumps():
    result = JobEvaluationResult.model_validate(BASE)
    result.fit = object()
    assert "fit" not in result.model_dump()
