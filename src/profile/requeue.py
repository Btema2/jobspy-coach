"""Revive pre-filtered rows and re-bucket evaluated rows after a rule, threshold or preference change (no LLM
call)."""
from dataclasses import dataclass
from typing import Any, Dict, List, Sequence, Tuple

from src.evaluator.scoring import (
    ScoringPolicy,
    facts_from_job,
    final_score,
    fit_columns,
    reject_cause,
    stored_fit,
)
from src.filters.pre_filter import pre_filter_job
from src.filters.rules import CompiledRule, match_title
from src.storage.db import STALE_PENDING_DAYS, Database

SAMPLE_LIMIT = 5


@dataclass(frozen=True)
class RequeueResult:
    checked: int
    requeued: int
    still_dropped: int
    too_old: int
    samples: Tuple[str, ...]


@dataclass(frozen=True)
class RebucketResult:
    checked: int
    changed: int
    skipped_missing: int
    to_digest: int
    to_dismissed: int
    samples: Tuple[str, ...]
    too_old: int = 0
    no_facts: int = 0  # rows without stored facts while a preference is set: location / language not re-decided
    # Rows whose score and status stayed but whose verdicts or reject cause changed (written, not counted above).
    details_updated: int = 0


def requeue_prefiltered(
    db: Database,
    rules: Sequence[CompiledRule],
    *,
    dry_run: bool = False,
    max_age_days: int = STALE_PENDING_DAYS,
) -> RequeueResult:
    """Send pre-filtered rows that pass ``rules`` back to ``unprocessed``.

    Rows older than ``max_age_days`` are only counted: they would expire before any digest, after the
    evaluation had already been paid for. Stub descriptions stay dropped.
    """
    rows = db.get_prefiltered_for_requeue(max_age_days)
    too_old = db.count_prefiltered_older_than(max_age_days)
    revive: List[int] = []
    samples: List[str] = []
    for job in rows:
        if pre_filter_job(job.title, job.description, rules).passed:
            revive.append(job.id)
            if len(samples) < SAMPLE_LIMIT:
                samples.append(job.title)
    requeued = len(revive) if dry_run else db.requeue_jobs(revive)
    return RequeueResult(len(rows), requeued, len(rows) - len(revive), too_old, tuple(samples))


def rebucket_evaluated(
    db: Database,
    policy: ScoringPolicy,
    *,
    dry_run: bool = False,
    max_age_days: int = STALE_PENDING_DAYS,
) -> RebucketResult:
    """Recompute the final score, bucket, fit verdicts and reject cause of evaluated rows from their stored
    model output and facts, under the current policy.

    Only ``pending`` and ``dismissed`` rows are looked at; a row that now reaches the WOW level simply joins
    the digest (no instant alert is ever sent from here). Rows without the stored fields are skipped, and rows
    older than ``max_age_days`` are only counted (``too_old``): a revived one would expire at the next digest.
    Rows without stored facts are still re-bucketed (thresholds, title rules); while a preference is set they
    are counted as ``no_facts``, because their location and language cannot be re-decided. A row whose
    fact-mode answer reported no work mode (reason ``facts_missing``) keeps its cap below WOW while a
    preference is set (``stored_fit``).

    ``changed``, ``to_digest``, ``to_dismissed`` and ``samples`` cover only rows whose score or status changed;
    a row whose only change is its verdicts or reject cause (e.g. the first re-score after an upgrade) is
    written too, but counted as ``details_updated``, so the user is never told that jobs moved when none did.
    Every count and sample comes from the rows actually written (a row alerted between the read and the write
    is skipped by the status guard and counted nowhere); a dry run counts the planned changes.
    """
    rows = db.get_rebucket_candidates(max_age_days)
    too_old = db.count_rebucket_older_than(max_age_days)
    changes: List[Tuple[int, float, str, Dict[str, Any]]] = []
    moved: List[Tuple[int, str, str]] = []  # (id, new status, title) of rows whose score or status changes
    details: List[int] = []
    skipped = no_facts = 0
    for job in rows:
        if None in (job.eval_raw_score, job.eval_is_core_role, job.eval_bonus_flag, job.eval_hard_reject):
            skipped += 1
            continue
        hit = match_title(job.title, policy.rules)
        title_reason = hit.reason if hit else None
        if policy.extracts_facts and facts_from_job(job) is None:
            no_facts += 1
        fit = stored_fit(job, policy)  # a row whose answer reported no work mode stays below WOW
        score = final_score(
            job.eval_raw_score,
            hard_reject=job.eval_hard_reject,
            bonus_flag=job.eval_bonus_flag,
            is_core_role=job.eval_is_core_role,
            title_reason=title_reason,
            policy=policy,
            fit=fit,
        )
        status = "pending" if score >= policy.digest_threshold else "dismissed"
        columns = fit_columns(fit)
        columns["eval_reject_cause"] = reject_cause(
            hard_reject=job.eval_hard_reject, raw=job.eval_raw_score, title_reason=title_reason, fit=fit
        )
        same_bucket = score == job.eval_score and status == job.notification_status
        if same_bucket and columns == _stored_columns(job):
            continue
        changes.append((job.id, score, status, columns))
        if same_bucket:
            details.append(job.id)
            continue
        moved.append((job.id, status, job.title))
    if not dry_run:  # count only the rows written (the status guard skips a row alerted meanwhile)
        written = db.apply_rebucket_ids(changes)
        moved = [item for item in moved if item[0] in written]
        details = [job_id for job_id in details if job_id in written]
    to_digest = sum(1 for _, status, _ in moved if status == "pending")
    samples = tuple(title for _, _, title in moved[:SAMPLE_LIMIT])
    return RebucketResult(
        len(rows), len(moved), skipped, to_digest, len(moved) - to_digest, samples, too_old, no_facts, len(details)
    )


def _stored_columns(job: Any) -> Dict[str, Any]:
    """The verdict and cause values a row holds, in the shape of ``fit_columns`` plus the cause."""
    return {
        "eval_location_verdict": job.eval_location_verdict,
        "eval_location_reason": job.eval_location_reason,
        "eval_language_verdict": job.eval_language_verdict,
        "eval_language_checks": job.eval_language_checks if job.eval_language_verdict is not None else None,
        "eval_reject_cause": job.eval_reject_cause,
    }
