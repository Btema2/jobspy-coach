"""Score post-processing as pure functions over a per-call ``ScoringPolicy``.

The policy carries everything that used to be frozen into the chain or read from ``.env``: the system
prompt, thresholds, bonus, the non-core cap, the title rules, the ids of remote-only queries and the
structured candidate preferences (languages, work locations). The same ``final_score`` re-buckets a stored row
(from its raw score, flags and extracted facts) without another LLM call.

Location and language are decided here, in code, from the facts the model extracted (``decide_fit``); the
model only judges them while the matching preference is empty.

The constants live here (not in ``chain.py``) so that ``chain`` can import this module; ``chain`` re-exports
them under their old names.
"""
from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, List, Optional, Tuple

from src.evaluator.places import (
    city_matches,
    display_place,
    job_city,
    job_country,
    location_country,
    place_city_and_country,
)
from src.evaluator.schemas import WORK_MODES, RequiredLanguageFact
from src.filters.rules import CompiledRule

# Imported as a module: ``preferences`` imports ``src.evaluator.places``, which runs this package's
# ``__init__``, so the module may still be initialising when this one is imported.
from src.profile import preferences
from src.profile.snapshot import ANY_COUNTRY, CandidateLanguage, WorkLocations

BONUS_POINTS = 1.5
BONUS_MIN_BASE_SCORE = 6.0
REJECT_CAP = 2.0
DIGEST_MAX_SCORE = 8.4  # no-profile default cap for non-core roles (WOW needs >= 8.5)
STRETCH_PENALTY = 1.0  # one level below a required language: the score drops by this much (never below 1.0)

# Location verdicts.
LOCATION_OK = "ok"
LOCATION_MISMATCH = "mismatch"
LOCATION_UNCLEAR = "unclear"

# Location reasons (one per row of the decision table).
REASON_REMOTE_OK = "remote_ok"
REASON_REMOTE_NOT_WANTED = "remote_not_wanted"
REASON_REMOTE_COUNTRY_OUTSIDE = "remote_country_outside"
REASON_REMOTE_COUNTRY_UNKNOWN = "remote_country_unknown"
REASON_ONSITE_NOT_WANTED = "onsite_not_wanted"
REASON_CITY_OK = "city_ok"
REASON_CITY_OUTSIDE = "city_outside"
REASON_CITY_UNKNOWN = "city_unknown"
REASON_UNKNOWN_CITY_OK = "unknown_city_ok"
REASON_UNKNOWN_CITY_OUTSIDE = "unknown_city_outside"
REASON_UNKNOWN_NO_CITY = "unknown_no_city"
# Fact mode, but the answer reported no work mode at all (an old-shape answer, a model that ignored the
# instruction): nothing could be decided (``facts_missing_fit``).
REASON_FACTS_MISSING = "facts_missing"
LOCATION_REASONS = (
    REASON_REMOTE_OK, REASON_REMOTE_NOT_WANTED, REASON_REMOTE_COUNTRY_OUTSIDE, REASON_REMOTE_COUNTRY_UNKNOWN,
    REASON_ONSITE_NOT_WANTED, REASON_CITY_OK, REASON_CITY_OUTSIDE, REASON_CITY_UNKNOWN,
    REASON_UNKNOWN_CITY_OK, REASON_UNKNOWN_CITY_OUTSIDE, REASON_UNKNOWN_NO_CITY, REASON_FACTS_MISSING,
)
# Reasons of the remote decision (also reached by ``unknown`` on a board-verified remote job).
REMOTE_REASONS = frozenset({
    REASON_REMOTE_OK, REASON_REMOTE_NOT_WANTED, REASON_REMOTE_COUNTRY_OUTSIDE, REASON_REMOTE_COUNTRY_UNKNOWN,
})

# Language verdicts (per required language and for the job: the worst one).
LANGUAGE_OK = "ok"
LANGUAGE_STRETCH = "stretch"
LANGUAGE_GAP = "gap"
_LANGUAGE_SEVERITY = {LANGUAGE_OK: 0, LANGUAGE_STRETCH: 1, LANGUAGE_GAP: 2}

# Reject causes, in priority order (one stored per row).
CAUSE_TITLE = "title"
CAUSE_LOCATION = "location"
CAUSE_LANGUAGE = "language"
CAUSE_DEALBREAKER = "dealbreaker"
REJECT_CAUSES = (CAUSE_TITLE, CAUSE_LOCATION, CAUSE_LANGUAGE, CAUSE_DEALBREAKER)


@dataclass(frozen=True)
class ScoringPolicy:
    system_prompt: str
    wow_threshold: float = 8.5
    digest_threshold: float = 6.5
    bonus_enabled: bool = False
    bonus_points: float = BONUS_POINTS
    core_cap: Optional[float] = DIGEST_MAX_SCORE
    rules: Optional[Tuple[CompiledRule, ...]] = None
    remote_filter_query_ids: FrozenSet[str] = frozenset()
    candidate_languages: Tuple[CandidateLanguage, ...] = ()
    work_locations: WorkLocations = WorkLocations()

    @property
    def extracts_facts(self) -> bool:
        """Fact mode: the model extracts work mode, office city and languages, and code decides them."""
        return bool(self.candidate_languages) or self.work_locations.is_set


# --- facts and decisions ------------------------------------------------------------------------------


@dataclass(frozen=True)
class RequiredLanguage:
    code: str
    level: Optional[str]
    required: bool = True
    quote: str = ""


@dataclass(frozen=True)
class JobFacts:
    work_mode: str  # remote | hybrid | onsite | unknown
    office_city: Optional[str]
    required_languages: Tuple[RequiredLanguage, ...] = ()


@dataclass(frozen=True)
class LanguageCheck:
    code: str
    need: Optional[str]  # the level the posting asks for (None: not stated)
    have: Optional[str]  # the candidate's level (None: the candidate lacks the language)
    verdict: str  # LANGUAGE_OK | LANGUAGE_STRETCH | LANGUAGE_GAP


@dataclass(frozen=True)
class FitDecision:
    location: Optional[str]  # None: no work-location preference
    location_reason: Optional[str]
    language: Optional[str]  # None: no language preference
    language_checks: Tuple[LanguageCheck, ...]
    reject: bool
    check_location: bool
    stretch: bool

    @property
    def location_rejects(self) -> bool:
        """The location part alone rejects the job (a mismatch, or unclear while unknown means reject)."""
        return self.location == LOCATION_MISMATCH or (
            self.location == LOCATION_UNCLEAR and self.reject and not self.check_location
        )

    @property
    def gap_codes(self) -> Tuple[str, ...]:
        """Codes of the required languages the candidate lacks or misses by two levels or more."""
        return tuple(c.code for c in self.language_checks if c.verdict == LANGUAGE_GAP)

    @property
    def failing_codes(self) -> Tuple[str, ...]:
        """Codes of every required language that is not ``ok`` (gaps and stretches)."""
        return tuple(c.code for c in self.language_checks if c.verdict != LANGUAGE_OK)


def _decide_remote(
    wl: WorkLocations, location: Optional[str], office_city: Optional[str], source_query: Optional[str]
) -> Tuple[str, str]:
    if wl.remote_countries == (ANY_COUNTRY,):
        return LOCATION_OK, REASON_REMOTE_OK
    if not wl.remote_countries:
        return LOCATION_MISMATCH, REASON_REMOTE_NOT_WANTED
    country = job_country(location, office_city, source_query)
    if country is None:
        return LOCATION_UNCLEAR, REASON_REMOTE_COUNTRY_UNKNOWN
    if country in wl.remote_countries:
        return LOCATION_OK, REASON_REMOTE_OK
    return LOCATION_MISMATCH, REASON_REMOTE_COUNTRY_OUTSIDE


def _listed(city: str, wl: WorkLocations, country: Optional[str]) -> bool:
    """``city`` is one of the listed cities; a table city in another country than ``country`` (the one named
    by the text the city came from) is not (``places.city_matches``)."""
    return any(city_matches(city, listed, country) for listed in wl.hybrid_onsite_cities)


def _decide_location(
    facts: JobFacts, wl: WorkLocations, location: Optional[str], remote_verified: bool, source_query: Optional[str]
) -> Tuple[str, str]:
    mode = facts.work_mode
    if mode == "remote" or (mode not in ("hybrid", "onsite") and remote_verified):
        return _decide_remote(wl, location, facts.office_city, source_query)
    if mode in ("hybrid", "onsite"):
        if not wl.hybrid_onsite_cities:
            return LOCATION_MISMATCH, REASON_ONSITE_NOT_WANTED
        # The country comes from the text the city came from (an office line and a job location can name
        # different places).
        city, country = place_city_and_country(facts.office_city, location)
        if city is None:
            return LOCATION_UNCLEAR, REASON_CITY_UNKNOWN
        if _listed(city, wl, country):
            return LOCATION_OK, REASON_CITY_OK
        return LOCATION_MISMATCH, REASON_CITY_OUTSIDE
    city = job_city(location)  # unknown work mode: the job's own city decides, never a mismatch
    if city is None:
        return LOCATION_UNCLEAR, REASON_UNKNOWN_NO_CITY
    if _listed(city, wl, location_country(location)):
        return LOCATION_OK, REASON_UNKNOWN_CITY_OK
    return LOCATION_UNCLEAR, REASON_UNKNOWN_CITY_OUTSIDE


def _decide_languages(
    facts: JobFacts, candidate: Tuple[CandidateLanguage, ...]
) -> Tuple[str, Tuple[LanguageCheck, ...]]:
    rank = preferences.LEVEL_RANK
    have_by_code = {lang.code: lang.level for lang in candidate}
    checks: List[LanguageCheck] = []
    for need in facts.required_languages:
        if not need.required:
            continue
        have = have_by_code.get(need.code)
        if have is None:
            verdict = LANGUAGE_GAP  # a language the candidate lacks, even when no level is stated
        elif need.level is None or need.level not in rank:
            verdict = LANGUAGE_OK
        else:
            short = rank[need.level] - rank.get(have, 0)
            verdict = LANGUAGE_OK if short <= 0 else LANGUAGE_STRETCH if short == 1 else LANGUAGE_GAP
        checks.append(LanguageCheck(need.code, need.level, have, verdict))
    worst = max((c.verdict for c in checks), key=_LANGUAGE_SEVERITY.__getitem__, default=LANGUAGE_OK)
    return worst, tuple(checks)


def decide_fit(
    facts: Optional[JobFacts],
    *,
    location: Optional[str],
    remote_verified: bool,
    source_query: Optional[str],
    policy: ScoringPolicy,
) -> Optional[FitDecision]:
    """The location and language verdicts for ``facts`` under the policy's preferences (design 2.4).

    None when there are no facts or neither preference is set.
    """
    if facts is None or not policy.extracts_facts:
        return None
    wl = policy.work_locations
    loc_verdict: Optional[str] = None
    loc_reason: Optional[str] = None
    if wl.is_set:
        loc_verdict, loc_reason = _decide_location(facts, wl, location, remote_verified, source_query)
    lang_verdict: Optional[str] = None
    checks: Tuple[LanguageCheck, ...] = ()
    if policy.candidate_languages:
        lang_verdict, checks = _decide_languages(facts, policy.candidate_languages)
    unclear = loc_verdict == LOCATION_UNCLEAR
    reject = (
        loc_verdict == LOCATION_MISMATCH
        or lang_verdict == LANGUAGE_GAP
        or (unclear and wl.unknown_mode == "reject")
    )
    return FitDecision(
        location=loc_verdict,
        location_reason=loc_reason,
        language=lang_verdict,
        language_checks=checks,
        reject=reject,
        check_location=unclear and wl.unknown_mode == "check",
        stretch=lang_verdict == LANGUAGE_STRETCH,
    )


def facts_missing_fit(policy: ScoringPolicy) -> Optional[FitDecision]:
    """The fit of a fact-mode answer that reported no work mode: no facts, so nothing is decided and nothing is
    rejected for location or language (whatever ``unknown_mode`` says); the location is ``unclear`` when a
    work-location preference is set (else None), the reason is always ``facts_missing`` (stored, so a re-score
    knows the row, ``stored_fit``), there is no language verdict, and ``check_location`` keeps the job below
    WOW. None outside fact mode."""
    if not policy.extracts_facts:
        return None
    located = policy.work_locations.is_set
    return FitDecision(
        location=LOCATION_UNCLEAR if located else None,
        location_reason=REASON_FACTS_MISSING,
        language=None,
        language_checks=(),
        reject=False,
        check_location=True,
        stretch=False,
    )


def fit_place(job: Any) -> Optional[str]:
    """The place the stored location decision read, for display (``places.display_place``): the remote
    country for a remote reason (also ``unknown`` on a board-verified remote job), the office city (else the
    job city) for hybrid / on-site, the job's own city for ``unknown`` and for a row without facts."""
    mode = getattr(job, "eval_work_mode", None)
    if getattr(job, "eval_location_reason", None) in REMOTE_REASONS:
        mode = "remote"
    return display_place(
        getattr(job, "eval_office_city", None),
        getattr(job, "location", None),
        mode,
        getattr(job, "source_query", None),
    )


def stored_fit(job: Any, policy: ScoringPolicy) -> Optional[FitDecision]:
    """The fit of a stored row under ``policy`` (re-scoring, no LLM call): decided from its stored facts; a
    row whose fact-mode answer reported no work mode (no facts, stored location reason ``facts_missing``)
    gets ``facts_missing_fit`` again, so it stays below WOW while a preference is set and its verdict follows
    the current preferences; None for every other row without facts and when no preference is set."""
    facts = facts_from_job(job)
    if facts is None:
        if getattr(job, "eval_location_reason", None) == REASON_FACTS_MISSING:
            return facts_missing_fit(policy)
        return None
    return decide_fit(
        facts,
        location=getattr(job, "location", None),
        remote_verified=getattr(job, "remote_status", None) == "verified",
        source_query=getattr(job, "source_query", None),
        policy=policy,
    )


# --- policies and scores --------------------------------------------------------------------------------


def no_profile_policy(
    system_prompt: str,
    wow_threshold: float = 8.5,
    digest_threshold: float = 6.5,
    *,
    bonus_enabled: bool = False,
) -> ScoringPolicy:
    """The policy used when there is no (usable) profile: legacy rules, the non-core cap at ``wow - 0.1``.

    The daemon and the chain both build it here, so they cannot drift apart.
    """
    return ScoringPolicy(
        system_prompt=system_prompt,
        wow_threshold=wow_threshold,
        digest_threshold=digest_threshold,
        bonus_enabled=bonus_enabled,
        core_cap=round(wow_threshold - 0.1, 6),
    )


def _blocks_wow(fit: Optional[FitDecision]) -> bool:
    return fit is not None and (fit.reject or fit.check_location or fit.stretch)


def final_score(
    raw: float,
    *,
    hard_reject: bool,
    bonus_flag: bool,
    is_core_role: bool,
    title_reason: Optional[str],
    policy: ScoringPolicy,
    fit: Optional[FitDecision] = None,
) -> float:
    """The stored score for a model score, its flags and (in fact mode) the fit decision.

    The caps are applied after rounding and are not themselves rounded, so a cap such as ``8.15`` never
    falls below an equal digest threshold; the lowest cap wins. With ``fit=None`` nothing changes.
    """
    score = min(10.0, max(1.0, float(raw)))
    if hard_reject or score <= REJECT_CAP:
        score = min(score, REJECT_CAP)
    elif bonus_flag and score >= BONUS_MIN_BASE_SCORE and policy.bonus_enabled:
        score = min(10.0, score + policy.bonus_points)
    if title_reason and score > REJECT_CAP:
        score = REJECT_CAP
    if fit is not None:
        if fit.reject:
            score = min(score, REJECT_CAP)
        elif fit.stretch:
            score = max(1.0, score - STRETCH_PENALTY)
    score = round(score, 1)
    caps: List[float] = []
    if policy.core_cap is not None and not is_core_role:
        caps.append(policy.core_cap)
    if fit is not None and (fit.check_location or fit.stretch):
        caps.append(round(policy.wow_threshold - 0.1, 6))  # no WOW
    if caps and score > min(caps):
        score = min(caps)
    return score


def decide_wow(
    score: float,
    *,
    hard_reject: bool,
    is_core_role: bool,
    policy: ScoringPolicy,
    fit: Optional[FitDecision] = None,
) -> bool:
    """WOW needs the threshold, no hard reject, a core role whenever the cap is on, and (in fact mode) a fit
    without reject, location check or language stretch."""
    return (
        score >= policy.wow_threshold
        and not hard_reject
        and (is_core_role or policy.core_cap is None)
        and not _blocks_wow(fit)
    )


def reject_cause(
    *, hard_reject: bool, raw: float, title_reason: Optional[str], fit: Optional[FitDecision]
) -> Optional[str]:
    """Why a row is rejected: title rule > location > language > dealbreaker (model); None when it is not."""
    if title_reason:
        return CAUSE_TITLE
    if fit is not None and fit.location_rejects:
        return CAUSE_LOCATION
    if fit is not None and fit.language == LANGUAGE_GAP:
        return CAUSE_LANGUAGE
    if hard_reject or float(raw) <= REJECT_CAP:
        return CAUSE_DEALBREAKER
    return None


def stored_reject_cause(job: Any) -> Optional[str]:
    """The reject cause of a stored row: the stored one, else (rows evaluated before causes were stored)
    derived from the flags: hard reject or raw <= ``REJECT_CAP`` -> dealbreaker, else a final score at or
    below ``REJECT_CAP`` -> title. A row with stored facts always had its cause computed (None: not rejected).
    """
    cause = getattr(job, "eval_reject_cause", None)
    if cause:
        return cause
    if getattr(job, "eval_work_mode", None) is not None:
        return None
    raw = getattr(job, "eval_raw_score", None)
    if getattr(job, "eval_hard_reject", None) or (raw is not None and raw <= REJECT_CAP):
        return CAUSE_DEALBREAKER
    score = getattr(job, "eval_score", None)
    if score is not None and score <= REJECT_CAP:
        return CAUSE_TITLE
    return None


# --- conversions ------------------------------------------------------------------------------------------


def _required_language(fact: RequiredLanguageFact) -> RequiredLanguage:
    return RequiredLanguage(fact.code, fact.level, fact.required, fact.quote)


def facts_from_result(result: Any) -> Optional[JobFacts]:
    """The facts of a validated model answer; None when it had no ``work_mode`` key at all (the model ignored
    the fact-mode instruction: then its office city and language list are not facts either, a missing list
    must not pass every language check). An explicit null or an unreadable value is the model saying it does
    not know: read as ``unknown``, the other facts are kept (``JobEvaluationResult.work_mode_reported``)."""
    mode = getattr(result, "work_mode", None)
    if mode is None:
        if not getattr(result, "work_mode_reported", False):
            return None
        mode = "unknown"
    languages = getattr(result, "required_languages", None) or []
    return JobFacts(
        work_mode=mode if mode in WORK_MODES else "unknown",
        office_city=getattr(result, "office_city", None),
        required_languages=tuple(
            _required_language(f) for f in languages if isinstance(f, RequiredLanguageFact)
        ),
    )


def facts_from_job(job: Any) -> Optional[JobFacts]:
    """The stored facts of a row; None when it has none (evaluated outside fact mode or before facts were
    stored). Damaged values are read leniently: an unusable language entry is dropped."""
    mode = getattr(job, "eval_work_mode", None)
    if mode is None:
        return None
    raw = getattr(job, "eval_required_languages", None)
    languages: List[RequiredLanguage] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            languages.append(_required_language(RequiredLanguageFact.model_validate(item)))
        except ValueError:  # pydantic's ValidationError is a ValueError
            continue
    city = getattr(job, "eval_office_city", None)
    return JobFacts(
        work_mode=mode if mode in WORK_MODES else "unknown",
        office_city=city if isinstance(city, str) and city.strip() else None,
        required_languages=tuple(languages),
    )


def language_checks_data(checks: Tuple[LanguageCheck, ...]) -> List[Dict[str, Optional[str]]]:
    """JSON-safe ``[{code, need, have, verdict}]``."""
    return [{"code": c.code, "need": c.need, "have": c.have, "verdict": c.verdict} for c in checks]


def fit_columns(fit: Optional[FitDecision]) -> Dict[str, Any]:
    """The verdict column values of a row (all None for ``fit=None``; the checks None without a language
    preference)."""
    if fit is None:
        return {
            "eval_location_verdict": None, "eval_location_reason": None, "eval_language_verdict": None,
            "eval_language_checks": None,
        }
    return {
        "eval_location_verdict": fit.location,
        "eval_location_reason": fit.location_reason,
        "eval_language_verdict": fit.language,
        "eval_language_checks": language_checks_data(fit.language_checks) if fit.language is not None else None,
    }


def remote_label(remote_status: Optional[str], found_with_remote_filter: bool) -> str:
    """The value of the job prompt's ``Remote:`` line."""
    if remote_status == "verified":
        return "yes"
    if found_with_remote_filter:
        return "unverified (found with the remote filter)"
    return "unverified"


def found_with_remote_filter(source_query: Optional[str], policy: ScoringPolicy) -> bool:
    """True when ``source_query`` (``<query id>|<board>``) names a query of a remote-only market."""
    if not source_query:
        return False
    return source_query.rsplit("|", 1)[0] in policy.remote_filter_query_ids
