"""Provider chain: NIM first, OpenRouter as fallback, one validated result per job.

``ProviderChainEvaluator.evaluate_job(job)`` is synchronous and thread-safe; one
shared instance serves every worker thread. It takes no alert thresholds and
never sets ``is_wow`` (the daemon derives that from the final score). Per-call behaviour (prompt, bonus,
non-core cap, title rules, remote line, and in fact mode the location and language decision from the
extracted facts) comes from an optional ``ScoringPolicy``; without one a lazily built no-profile default is
used. Worker threads only compute here: storing the facts and verdicts is the daemon thread's job.

Breaker accounting lives HERE and only here. For every provider the chain calls
``breaker.allow()`` once; only when that returned True does it settle the breaker,
exactly once, in a ``finally`` (record_success / record_failure /
open_immediately, else release_probe). A caller whose ``allow()`` was refused
never touches that breaker, so it cannot free another thread's half-open probe.
Providers merely raise typed errors (see ``providers.py``).

Outcome rules per job:
  * valid answer from a provider           -> post-process and return it
  * provider-wide trouble (transient, 429, quota, bad key, missing model,
    open breaker)                          -> try the next provider
  * invalid answer (unparseable, schema-invalid, empty, truncated) -> retry once
    on the same provider (x1.5 max_tokens after truncation), then next provider
  * nobody answered validly and at least one reachable provider judged the job
    unusable (invalid / truncated after the retry, or HTTP 400/413/422)
                                           -> ``EvaluationRejected`` (job-specific, counts an
    attempt; otherwise one bad job would stall every batch whenever a fallback is down)
  * every provider was skipped or failed provider-wide (open breaker, spent quota,
    bad key, missing model, unexpected status, transient exhaustion)
                                           -> ``ProvidersUnavailable``

Invalid-answer breaker policy: a per-provider streak of consecutive invalid JOBS
(thread-safe, reset by any valid answer) is kept. It is NOT reset when it reaches
the threshold (3): from then on every further invalid job records one breaker failure.
"""

import logging
import threading
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import ValidationError

from src.evaluator.circuit_breaker import CircuitBreaker
from src.evaluator.errors import (
    AuthenticationFailed,
    BadRequest,
    ConfigurationError,
    EvaluationRejected,
    InvalidResponse,
    ModelNotFound,
    PermanentProviderError,
    ProvidersUnavailable,
    QuotaExhausted,
    ResponseTruncated,
    StopRequested,
    TransientProviderError,
)
from src.evaluator.parsing import extract_json_payload
from src.evaluator.prompts import build_job_user_prompt, build_system_prompt
from src.evaluator.providers import NvidiaNimProvider, OpenRouterProvider, strip_think
from src.evaluator.rate_limiter import SlidingWindowRateLimiter
from src.evaluator.schemas import JobEvaluationResult
from src.evaluator.scoring import (  # noqa: F401  (constants re-exported for existing importers)
    BONUS_MIN_BASE_SCORE,
    BONUS_POINTS,
    DIGEST_MAX_SCORE,
    REJECT_CAP,
    ScoringPolicy,
    decide_fit,
    facts_from_result,
    facts_missing_fit,
    final_score,
    fit_columns,
    found_with_remote_filter,
    no_profile_policy,
    reject_cause,
    remote_label,
)
from src.filters.rules import match_title
from src.storage.models import JobPosting

logger = logging.getLogger(__name__)

INVALID_RETRIES_PER_PROVIDER = 1
INVALID_STREAK_BREAKER_THRESHOLD = 3
TRUNCATION_RETRY_FACTOR = 1.5

_OK = "ok"
_JOB_FAULT = "job"  # this provider judged the job unusable; not an outage
_UNAVAILABLE = "unavailable"  # provider-wide: skipped or failed


class ProviderChainEvaluator:
    def __init__(
        self,
        providers: Sequence[Any],
        stop_event: Optional[threading.Event] = None,
        system_prompt: Optional[str] = None,
        invalid_streak_threshold: int = INVALID_STREAK_BREAKER_THRESHOLD,
        bonus_enabled: Optional[bool] = None,
        wow_threshold: float = 8.5,
        digest_threshold: float = 6.5,
    ):
        if not providers:
            raise ValueError("ProviderChainEvaluator needs at least one provider")
        self.providers: List[Any] = list(providers)
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self._invalid_streak_threshold = invalid_streak_threshold
        self._streak_lock = threading.Lock()
        self._invalid_streaks: Dict[str, int] = {}
        # Nothing is read from disk here: a fresh clone without a profile must construct. The no-profile
        # default policy (``bonus_enabled`` as given, default off) is built on first use.
        self._system_prompt = system_prompt
        self._bonus_enabled = bool(bonus_enabled)
        self._wow_threshold = wow_threshold
        self._digest_threshold = digest_threshold
        self._default_policy: Optional[ScoringPolicy] = None
        self._default_lock = threading.Lock()

    def stop(self) -> None:
        """Wake every blocked worker and make further evaluations raise StopRequested."""
        self.stop_event.set()

    # ----- public -----

    def evaluate_job(
        self,
        job: JobPosting,
        system_prompt: Optional[str] = None,
        policy: Optional[ScoringPolicy] = None,
    ) -> JobEvaluationResult:
        """Evaluate one job under ``policy`` (default: the no-profile policy).

        Prompt precedence: ``system_prompt`` argument, then ``policy.system_prompt``. Both are passed down
        as arguments and never stored, so concurrent workers cannot see each other's prompt or policy.
        """
        self._check_stop()
        if policy is None:
            policy = self._get_default_policy()
        prompt = policy.system_prompt if system_prompt is None else system_prompt
        user_prompt = build_job_user_prompt(
            title=job.title,
            company=job.company,
            location=job.location,
            remote=remote_label(job.remote_status, found_with_remote_filter(job.source_query, policy)),
            description=job.description,
        )
        job_fault = False
        for provider in self.providers:
            self._check_stop()
            if not provider.is_available():
                logger.debug("Skipping %s: unavailable (quota)", provider.name)
                continue
            status, result, model_used, latency = self._try_provider(provider, user_prompt, prompt)
            if status == _OK:
                result.eval_model = model_used
                final = self._postprocess(result, job, policy)
                logger.info(
                    "Evaluated via %s (model %s) in %.1fs -> score %.1f",
                    provider.name, model_used, latency, final.score,
                )
                return final
            if status == _JOB_FAULT:
                job_fault = True
        if job_fault:
            raise EvaluationRejected("no provider produced a valid answer for this job")
        raise ProvidersUnavailable("no provider could evaluate the job")

    # ----- internals -----

    def _get_default_policy(self) -> ScoringPolicy:
        """The policy used when the caller passes none; built once, on first use."""
        policy = self._default_policy
        if policy is not None:  # lock-free fast path: the attribute is only ever set once, to a frozen value
            return policy
        with self._default_lock:
            if self._default_policy is None:
                prompt = self._system_prompt if self._system_prompt is not None else build_system_prompt()
                self._default_policy = no_profile_policy(
                    prompt, self._wow_threshold, self._digest_threshold, bonus_enabled=self._bonus_enabled
                )
            return self._default_policy

    def _check_stop(self) -> None:
        if self.stop_event.is_set():
            raise StopRequested("stop requested")

    def _try_provider(
        self, provider: Any, user_prompt: str, system_prompt: str
    ) -> Tuple[str, Optional[JobEvaluationResult], Optional[str], float]:
        breaker: CircuitBreaker = provider.breaker
        if not breaker.allow():
            logger.debug("Skipping %s: circuit breaker open", provider.name)
            return _UNAVAILABLE, None, None, 0.0

        settled = False
        try:
            max_tokens: Optional[int] = None
            result: Optional[JobEvaluationResult] = None
            completion = None
            for _ in range(1 + INVALID_RETRIES_PER_PROVIDER):
                try:
                    completion = provider.complete(system_prompt, user_prompt, max_tokens)
                    result = self._parse(completion.content)
                except InvalidResponse as exc:
                    result = None
                    logger.warning("%s returned an invalid response (%s)", provider.name, type(exc).__name__)
                    if isinstance(exc, ResponseTruncated):
                        max_tokens = int(provider.max_tokens * TRUNCATION_RETRY_FACTOR)
                    continue
                break

            if result is not None:
                breaker.record_success()
                settled = True
                self._reset_streak(provider)
                return _OK, result, completion.model_used, completion.latency

            if self._bump_streak(provider):
                breaker.record_failure()
                settled = True
            return _JOB_FAULT, None, None, 0.0
        except AuthenticationFailed:
            breaker.open_immediately()
            settled = True
            return _UNAVAILABLE, None, None, 0.0
        except BadRequest:
            return _JOB_FAULT, None, None, 0.0  # request-specific: not a breaker failure
        except (ModelNotFound, TransientProviderError, PermanentProviderError):
            breaker.record_failure()
            settled = True
            return _UNAVAILABLE, None, None, 0.0
        except QuotaExhausted:
            return _UNAVAILABLE, None, None, 0.0
        finally:
            if not settled:
                breaker.release_probe()

    def _bump_streak(self, provider: Any) -> bool:
        """Count one invalid job; True once the streak is at/after the threshold (never auto-reset)."""
        with self._streak_lock:
            count = self._invalid_streaks.get(provider.name, 0) + 1
            self._invalid_streaks[provider.name] = count
            return count >= self._invalid_streak_threshold

    def _reset_streak(self, provider: Any) -> None:
        with self._streak_lock:
            self._invalid_streaks[provider.name] = 0

    @staticmethod
    def _parse(content: str) -> JobEvaluationResult:
        try:
            data = extract_json_payload(strip_think(content or ""))
        except ValueError:
            raise InvalidResponse(f"response is not valid JSON ({len(content or '')} chars)") from None
        if not isinstance(data, dict):
            raise InvalidResponse("JSON payload is not an object")
        try:
            return JobEvaluationResult.model_validate(data)
        except ValidationError as exc:
            raise InvalidResponse(f"schema-invalid payload ({exc.error_count()} errors)") from None

    def _postprocess(self, result: JobEvaluationResult, job: JobPosting, policy: ScoringPolicy) -> JobEvaluationResult:
        raw = min(10.0, max(1.0, float(result.score)))
        result.raw_score = raw  # kept so scores can be re-bucketed later without another LLM call
        hit = match_title(job.title, policy.rules)
        title_reason = hit.reason if hit else None
        if result.matches_bonus_criteria and not policy.bonus_enabled:
            logger.debug("Model set matches_bonus_criteria but no bonus criteria are configured; bonus ignored")
        # Fact mode: code decides location and languages from the extracted facts. Outside it the facts are
        # cleared, so nothing is stored that no preference asked for; likewise when a fact-mode answer had no
        # ``work_mode`` key at all (nothing is decided then: never a reject, never a WOW). An explicit null is
        # read as ``unknown`` with the other facts kept (``facts_from_result``).
        fit = None
        facts = facts_from_result(result) if policy.extracts_facts else None
        if facts is not None:
            result.work_mode = facts.work_mode
            result.office_city = facts.office_city
            fit = decide_fit(
                facts,
                location=job.location,
                remote_verified=job.remote_status == "verified",
                source_query=job.source_query,
                policy=policy,
            )
        else:
            result.work_mode = None
            result.office_city = None
            result.required_languages = []
            if policy.extracts_facts:
                fit = facts_missing_fit(policy)
                logger.info("Facts missing: %r: the answer reported no work mode; nothing decided (no WOW)", job.title)
        final = final_score(
            raw,
            hard_reject=result.hard_reject,
            bonus_flag=result.matches_bonus_criteria,
            is_core_role=result.is_core_role,
            title_reason=title_reason,
            policy=policy,
            fit=fit,
        )
        if title_reason and not result.hard_reject and raw > REJECT_CAP:
            result.reasoning = f"{result.reasoning} [Title safety net: {title_reason}; score capped at {REJECT_CAP}]"

        # WOW is reserved for core roles: any other role stays in the digest band, however high the model
        # scored it or however much the bonus lifted it. A missing flag counts as false.
        cap = policy.core_cap
        if cap is not None and not result.is_core_role and final == cap:
            uncapped = final_score(
                raw,
                hard_reject=result.hard_reject,
                bonus_flag=result.matches_bonus_criteria,
                is_core_role=True,
                title_reason=title_reason,
                policy=policy,
                fit=fit,
            )
            if uncapped > cap:
                logger.info(
                    "Core-role cap: %r raw model score %.1f, final score %g "
                    "(is_core_role=false, capped at %g)",
                    job.title, float(result.score), cap, cap,
                )

        # Pipeline fields: never trusted from the model, always overwritten.
        columns = fit_columns(fit)
        result.location_verdict = columns["eval_location_verdict"]
        result.location_reason = columns["eval_location_reason"]
        result.language_verdict = columns["eval_language_verdict"]
        result.language_checks = columns["eval_language_checks"] or []
        result.reject_cause = reject_cause(
            hard_reject=result.hard_reject, raw=raw, title_reason=title_reason, fit=fit
        )
        result.fit = fit
        if facts is not None and fit is not None and (fit.reject or fit.check_location or fit.stretch):
            logger.info(
                "Fit: %r location=%s (%s) language=%s raw model score %.1f, final score %g%s",
                job.title, fit.location, fit.location_reason, fit.language, raw, final,
                " (no WOW)" if not fit.reject else "",
            )

        result.score = final
        result.is_wow = False  # decided by the daemon from the final score, never by the model
        return result


def build_chain_from_settings(
    settings: Optional[Any] = None,
    stop_event: Optional[threading.Event] = None,
    system_prompt: Optional[str] = None,
    bonus_enabled: Optional[bool] = None,
) -> ProviderChainEvaluator:
    """Build the chain from ``Settings``: NIM iff a key is set, OpenRouter iff key + pinned models.

    Raises ``ConfigurationError`` when no provider is enabled. Called lazily by the
    daemon, never at import or construction time.
    """
    if settings is None:
        from src.config import get_settings

        settings = get_settings()
    stop_event = stop_event if stop_event is not None else threading.Event()

    def make_breaker() -> CircuitBreaker:
        return CircuitBreaker(settings.llm_breaker_failures, settings.llm_breaker_cooldown_seconds)

    providers: List[Any] = []
    if settings.nim_enabled:
        providers.append(
            NvidiaNimProvider(
                api_key=settings.nvidia_api_key.strip(),
                model=settings.nvidia_model,
                base_url=settings.nvidia_base_url,
                limiter=SlidingWindowRateLimiter(settings.nvidia_rpm_limit, 60.0, stop_event=stop_event),
                breaker=make_breaker(),
                stop_event=stop_event,
                timeout=settings.nvidia_timeout_seconds,
                max_tokens=settings.nvidia_max_tokens,
                temperature=settings.nvidia_temperature,
                reasoning_effort=settings.nvidia_reasoning_effort,
                workers=settings.eval_max_workers,
            )
        )
    if settings.openrouter_enabled:
        providers.append(
            OpenRouterProvider(
                api_key=settings.openrouter_api_key.strip(),
                models=settings.openrouter_models,
                base_url=settings.openrouter_base_url,
                limiter=SlidingWindowRateLimiter(settings.openrouter_rpm_limit, 60.0, stop_event=stop_event),
                breaker=make_breaker(),
                stop_event=stop_event,
                timeout=settings.openrouter_timeout_seconds,
                daily_budget=settings.openrouter_daily_budget,
                workers=settings.eval_max_workers,
            )
        )
    elif settings.openrouter_api_key and settings.openrouter_api_key.strip():
        logger.warning(
            "OPENROUTER_API_KEY is set but OPENROUTER_MODELS is empty: the OpenRouter fallback is disabled "
            "(the legacy OPENROUTER_MODEL router is no longer used)."
        )

    if not providers:
        raise ConfigurationError(
            "No LLM provider is configured. Set NVIDIA_API_KEY (primary), and/or OPENROUTER_API_KEY "
            "together with OPENROUTER_MODELS (fallback), in .env."
        )
    return ProviderChainEvaluator(
        providers,
        stop_event=stop_event,
        system_prompt=system_prompt,
        bonus_enabled=bonus_enabled,
        wow_threshold=settings.wow_score_threshold,
        digest_threshold=settings.digest_score_threshold,
    )
