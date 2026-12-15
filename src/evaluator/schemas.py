import math
import re
from typing import Any, Dict, List, Literal, Optional

from pydantic import AliasChoices, BaseModel, Field, OnErrorOmit, PrivateAttr, field_validator, model_validator

# Imported as a module (not ``from ... import name``): ``preferences`` imports ``src.evaluator.places``, which
# runs this package's ``__init__``, so the module may still be initialising here; its functions are looked
# up when a value is validated.
from src.profile import preferences

WorkMode = Literal["remote", "hybrid", "onsite", "unknown"]
WORK_MODES = ("remote", "hybrid", "onsite", "unknown")

OFFICE_CITY_MAX_CHARS = 80
LANGUAGE_QUOTE_MAX_CHARS = 80

_WORK_MODE_ALIASES = {
    "on-site": "onsite", "on site": "onsite", "office": "onsite", "in office": "onsite",
    "in-office": "onsite", "fully remote": "remote",
}
# Answers a model gives for "no city" (never a city name).
_NO_CITY_WORDS = frozenset({
    "null", "none", "n/a", "na", "unknown", "not specified", "unspecified", "not stated", "not mentioned", "-",
})
_FALSE_WORDS = frozenset({"false", "no"})
_CONTROL_RE = re.compile("[\x00-\x1f\x7f-\x9f  ​-‍⁠﻿‪-‮⁦-⁩]")
_CODE_RE = re.compile(r"[a-z]{2}")


def _clean_text(value: str, limit: int) -> str:
    """Whitespace collapsed, other control and bidi characters removed, cut to ``limit``."""
    return " ".join(_CONTROL_RE.sub("", " ".join(value.split())).split())[:limit].strip()


class RequiredLanguageFact(BaseModel):
    """One language a posting asks for, as the model read it (lenient: a bad item is dropped, not fatal)."""

    code: str
    level: Optional[str] = None
    required: bool = True
    quote: str = ""

    @field_validator("code", mode="before")
    @classmethod
    def _code(cls, value: Any) -> Any:
        if not isinstance(value, str):
            return value  # fails the ``str`` check: the item is dropped
        code = preferences.language_code(value.strip().lower())
        if code is None or not _CODE_RE.fullmatch(code):
            raise ValueError("not a two-letter language code")
        return code

    @field_validator("level", mode="before")
    @classmethod
    def _level(cls, value: Any) -> Optional[str]:
        if not isinstance(value, str):
            return None
        return preferences.level_from_text(value)

    @field_validator("required", mode="before")
    @classmethod
    def _required(cls, value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, str) and value.strip().lower() in _FALSE_WORDS:
            return False
        return True

    @field_validator("quote", mode="before")
    @classmethod
    def _quote(cls, value: Any) -> str:
        if not isinstance(value, str):
            return ""
        return _clean_text(value, LANGUAGE_QUOTE_MAX_CHARS)


class JobEvaluationResult(BaseModel):
    score: float = Field(ge=1.0, le=10.0, description="Match score between 1.0 and 10.0 (out-of-range values are clamped)")
    is_wow: bool = Field(default=False, description="Set by the pipeline from the final score; the LLM need not provide it")
    summary: str = Field(
        min_length=10,
        validation_alias=AliasChoices("summary", "summary_uk"),
        description="1-2 sentence executive summary (language set by the profile); the old key summary_uk is accepted",
    )
    reasoning: str = Field(description="English reasoning")
    language_requirements: List[str] = Field(default_factory=list)
    pros: List[str] = Field(default_factory=list)
    cons: List[str] = Field(default_factory=list)
    hard_reject: bool = Field(default=False, description="Role matches a hard-reject rule of the rubric")
    matches_bonus_criteria: bool = Field(default=False, description="Posting explicitly values the bonus criteria described in the local profile")
    is_core_role: bool = Field(
        default=False,
        validation_alias=AliasChoices("is_core_role", "role_is_direct_coaching"),
        description="Role is a core role of the profile; the old key role_is_direct_coaching is accepted",
    )
    eval_model: Optional[str] = Field(default=None, description="Model that actually produced the evaluation")
    raw_score: Optional[float] = Field(
        default=None,
        description="Clamped model score before bonus, reject cap, title safety net and non-core cap (set by the pipeline)",
    )

    # Facts the model extracts in fact mode (all optional and lenient: a malformed fact never fails the answer).
    work_mode: Optional[WorkMode] = Field(default=None, description="remote | hybrid | onsite | unknown")
    office_city: Optional[str] = Field(default=None, description="City of the office the job is tied to")
    required_languages: List[OnErrorOmit[RequiredLanguageFact]] = Field(default_factory=list)

    # Set by the pipeline from the facts and the profile (never trusted from the model, always overwritten).
    location_verdict: Optional[str] = None
    location_reason: Optional[str] = None
    language_verdict: Optional[str] = None
    language_checks: List[Dict[str, Any]] = Field(default_factory=list)
    reject_cause: Optional[str] = None
    fit: Optional[Any] = Field(default=None, exclude=True, description="FitDecision for the daemon's WOW decision")

    # Whether the validated input carried a ``work_mode`` key at all (null and unreadable values included),
    # taken from ``model_fields_set`` at validation time, so a later assignment by the pipeline cannot change it.
    _work_mode_reported: bool = PrivateAttr(default=False)

    @property
    def work_mode_reported(self) -> bool:
        """The answer had a ``work_mode`` key: a null or unreadable value is the model saying it does not
        know (``unknown``); only an absent key means it ignored the fact-mode instruction."""
        return self._work_mode_reported

    @field_validator("score", mode="before")
    @classmethod
    def _clamp_score(cls, value: Any) -> Any:
        """Clamp numeric scores into [1.0, 10.0]; leave non-numeric input for normal validation to reject."""
        if isinstance(value, bool):
            return value
        try:
            number = float(value)
        except (TypeError, ValueError):
            return value
        if math.isnan(number):
            return value
        return min(10.0, max(1.0, number))

    @field_validator("work_mode", mode="before")
    @classmethod
    def _work_mode(cls, value: Any) -> Optional[str]:
        if value is None:
            return None
        if not isinstance(value, str):
            return "unknown"
        mode = " ".join(value.strip().lower().split())
        mode = _WORK_MODE_ALIASES.get(mode, mode)
        return mode if mode in WORK_MODES else "unknown"

    @field_validator("office_city", mode="before")
    @classmethod
    def _office_city(cls, value: Any) -> Optional[str]:
        if not isinstance(value, str):
            return None
        city = _clean_text(value, OFFICE_CITY_MAX_CHARS)
        if not city or city.lower() in _NO_CITY_WORDS:
            return None
        return city

    @field_validator("required_languages", mode="before")
    @classmethod
    def _languages_list(cls, value: Any) -> Any:
        return value if isinstance(value, list) else []

    @field_validator("location_verdict", "location_reason", "language_verdict", "reject_cause", mode="before")
    @classmethod
    def _pipeline_text(cls, value: Any) -> Optional[str]:
        return value if isinstance(value, str) else None

    @field_validator("language_checks", mode="before")
    @classmethod
    def _pipeline_checks(cls, value: Any) -> List[Dict[str, Any]]:
        if not isinstance(value, list):
            return []
        return [item for item in value if isinstance(item, dict)]

    @model_validator(mode="after")
    def _note_work_mode_key(self) -> "JobEvaluationResult":
        self._work_mode_reported = "work_mode" in self.model_fields_set
        return self
