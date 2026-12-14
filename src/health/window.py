"""What happened since the last morning message: ``WindowStats`` (from the run log and the jobs) and the tip.

The numbers are counted here, in code; only the short "why most jobs missed" summary comes from an AI call
(``src/health/summary.py``). The tip is picked by fixed rules (``choose_tip``) and names existing bot commands.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Sequence, Tuple

from src.health.detect import find_gaps
from src.health.records import CycleRecord
from src.storage.db import Database, WindowJobCounts
from src.storage.models import JobPosting

DEFAULT_WINDOW_HOURS = 24
MAX_WINDOW_DAYS = 7
MISSES_SHOWN = 3
_MAX_DROP_REASONS = 3
_MAX_PROBLEMS = 3
CLOSE_MISS_POINTS = 1.0  # a best miss this close to the threshold suggests looking at the threshold

DROP_TERM = "term"  # a profile rule's term
DROP_SHORT = "short_description"
DROP_EMPTY_TITLE = "empty_title"
DROP_OTHER = "other"  # a built-in (seed) rule or a legacy reason


@dataclass(frozen=True)
class DropReason:
    kind: str
    text: str  # the term or the reason; empty for the fixed kinds
    count: int


@dataclass(frozen=True)
class WindowStats:
    since: datetime
    now: datetime
    first: bool  # no earlier morning message: the window is the last 24 h
    runs: int
    searches_ok: int
    searches_empty: int
    searches_failed: int
    problems: Tuple[Tuple[str, str, int], ...]  # (board, reason, count), most frequent first
    gaps: Tuple[Tuple[datetime, Optional[datetime]], ...]
    counts: WindowJobCounts
    drops: Tuple[DropReason, ...]
    misses: Tuple[JobPosting, ...]
    paused: bool

    @property
    def searches(self) -> int:
        return self.searches_ok + self.searches_empty + self.searches_failed


def window_start(last_morning: Optional[datetime], now: datetime) -> Tuple[datetime, bool]:
    """``(since, first)``: since the last morning message (at most 7 days back), else the last 24 h."""
    if last_morning is None or last_morning >= now:
        return now - timedelta(hours=DEFAULT_WINDOW_HOURS), True
    return max(last_morning, now - timedelta(days=MAX_WINDOW_DAYS)), False


def _drop_reason(rule_key: Optional[str], reason: Optional[str]) -> Tuple[str, str]:
    if rule_key:
        parts = rule_key.split(":", 2)
        if parts[0] == "seed" and len(parts) == 3:
            return DROP_OTHER, parts[2].replace("_", " ").lower()
        if len(parts) == 3:
            return DROP_TERM, parts[2]
        return DROP_OTHER, rule_key
    text = (reason or "").strip()
    if text.startswith("DESCRIPTION_TOO_SHORT"):
        return DROP_SHORT, ""
    if text.startswith("TITLE_EMPTY"):
        return DROP_EMPTY_TITLE, ""
    return DROP_OTHER, text.split(":", 1)[0].replace("_", " ").lower()[:60] or "?"


def group_drops(rows: Sequence[Tuple[Optional[str], Optional[str], int]]) -> Tuple[DropReason, ...]:
    """The drop reasons of the window, most frequent first (top 3)."""
    totals: Dict[Tuple[str, str], int] = {}
    for rule_key, reason, count in rows:
        key = _drop_reason(rule_key, reason)
        totals[key] = totals.get(key, 0) + count
    ranked = sorted(totals.items(), key=lambda item: (-item[1], item[0]))[:_MAX_DROP_REASONS]
    return tuple(DropReason(kind, text, count) for (kind, text), count in ranked)


def _problems(cycles: Sequence[CycleRecord]) -> Tuple[Tuple[str, str, int], ...]:
    totals: Dict[Tuple[str, str], int] = {}
    for cycle in cycles:
        for board, counts in cycle.boards:
            for reason, n in counts.reasons:
                totals[(board, reason)] = totals.get((board, reason), 0) + n
    ranked = sorted(totals.items(), key=lambda item: -item[1])[:_MAX_PROBLEMS]
    return tuple((board, reason, n) for (board, reason), n in ranked)


def collect_window(
    db: Database,
    *,
    since: datetime,
    now: datetime,
    first: bool,
    threshold: float,
    interval_hours: float,
    paused: bool,
) -> WindowStats:
    cycles: List[CycleRecord] = db.get_cycles_since(since)
    before = db.get_last_cycle_before(since)
    timeline = ([before] if before is not None else []) + cycles
    return WindowStats(
        since=since,
        now=now,
        first=first,
        runs=len(cycles),
        searches_ok=sum(c.calls_ok for c in cycles),
        searches_empty=sum(c.calls_empty for c in cycles),
        searches_failed=sum(c.calls_failed for c in cycles),
        problems=_problems(cycles),
        gaps=tuple(find_gaps(timeline, since, now, interval_hours)),
        counts=db.get_window_job_counts(since, threshold),
        drops=group_drops(db.get_drop_breakdown(since)),
        misses=tuple(db.get_closest_misses(since, limit=MISSES_SHOWN)),
        paused=paused,
    )


def fmt_threshold(value: float) -> str:
    return f"{value:g}"


def choose_tip(stats: WindowStats, threshold: float, core_cap_on: bool) -> Tuple[str, Dict[str, str]]:
    """The tip of a quiet day: an i18n key and its values. The first rule that applies wins."""
    counts = stats.counts
    if stats.paused:
        return "tip_paused", {}
    if stats.searches == 0:
        return "tip_no_searches", {}
    if stats.searches_ok + stats.searches_empty == 0:
        return "tip_all_failed", {}
    if counts.new_jobs == 0:
        return "tip_no_new", {}
    if counts.dropped > 0 and counts.dropped * 2 >= counts.new_jobs:
        return "tip_rules", {}
    if counts.scored == 0:
        return "tip_unscored", {}
    if core_cap_on and counts.not_core * 2 >= counts.scored:
        return "tip_core", {}
    if counts.hard_rejects * 2 >= counts.scored:
        return "tip_dealbreakers", {}
    best = stats.misses[0].eval_score if stats.misses else None
    if best is not None and threshold - best <= CLOSE_MISS_POINTS:
        return "tip_close", {"threshold": fmt_threshold(threshold)}
    return "tip_scores", {}
