"""Problems the bot can see in its own run log, the alert tracker, and gaps where no cycle ran.

A problem is alerted once (``ProblemTracker``) and gets a "back to normal" line when a later cycle shows it is
gone. A cycle that cannot tell (the profile is paused, nothing was there to score) leaves the state of the
problems it cannot judge unchanged: ``Detection.is_decided`` is False for them, so they are neither alerted nor
recovered. Alert texts are plain English (like the run report); every value is HTML-escaped.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, FrozenSet, List, Optional, Sequence, Tuple

from src.bot.render import esc
from src.health.records import AI_DOWN, AI_IDLE, AI_NO_KEY, SKIP_DB_BUSY, CycleRecord

FAILED_RUNS = 2  # every search failed in this many scraping cycles in a row
AI_DOWN_RUNS = 2  # no provider answered in this many cycles in a row (cycles with nothing to score not counted)
NO_NEW_HOURS = 24.0
BOARD_FAILED_HOURS = 24.0
GAP_FACTOR = 2.0  # a pause between cycles longer than this many scrape intervals is a gap
_MAX_REASONS = 3

KEY_SEARCHES = "searches_failed"
KEY_NO_NEW = "no_new_jobs"
KEY_AI = "ai_down"
BOARD_PREFIX = "board:"


@dataclass(frozen=True)
class Problem:
    key: str
    alert: str
    recovery: str


@dataclass(frozen=True)
class Detection:
    """The problems active now, and which problem states the newest cycles can judge at all."""

    active: Dict[str, Problem]
    searches_decided: bool
    decided_boards: FrozenSet[str]
    ai_decided: bool

    def is_decided(self, key: str) -> bool:
        if key == KEY_AI:
            return self.ai_decided
        if key == KEY_SEARCHES:
            return self.searches_decided
        if key == KEY_NO_NEW:
            return self.searches_decided and KEY_SEARCHES not in self.active
        if key.startswith(BOARD_PREFIX):
            return (
                self.searches_decided
                and KEY_SEARCHES not in self.active
                and key[len(BOARD_PREFIX):] in self.decided_boards
            )
        return True


def _hours(delta: timedelta) -> int:
    return int(delta.total_seconds() // 3600)


def _reason_text(cycles: Sequence[CycleRecord], board: Optional[str] = None) -> str:
    """The most frequent problem reasons of these cycles (``board: reason``, or only the reason for one board)."""
    totals: Dict[Tuple[str, str], int] = {}
    for cycle in cycles:
        for name, counts in cycle.boards:
            if board is not None and name != board:
                continue
            for reason, n in counts.reasons:
                totals[(name, reason)] = totals.get((name, reason), 0) + n
    ranked = sorted(totals.items(), key=lambda item: -item[1])[:_MAX_REASONS]
    if board is not None:
        return ", ".join(esc(reason) for (_, reason), _ in ranked)
    return "; ".join(f"{esc(name)}: {esc(reason)}" for (name, reason), _ in ranked)


def _searches_problem(scraping: Sequence[CycleRecord]) -> Optional[Problem]:
    streak = []
    for cycle in reversed(scraping):
        if not cycle.all_failed:
            break
        streak.append(cycle)
    if len(streak) < FAILED_RUNS:
        return None
    reasons = _reason_text(streak)
    text = f"⚠️ <b>Every search failed in the last {len(streak)} runs.</b>"
    if reasons:
        text += f"\n{reasons}"
    text += "\nThe bot is running but cannot fetch jobs. /stats shows the searches."
    return Problem(KEY_SEARCHES, text, "✅ Searches work again.")


def _no_new_problem(cycles: Sequence[CycleRecord], now: datetime) -> Optional[Problem]:
    start: Optional[datetime] = None
    for cycle in reversed(cycles):
        if cycle.skip_reason == SKIP_DB_BUSY:
            continue  # a busy database says nothing about the boards
        if not cycle.scraped or cycle.total_new > 0:
            break
        start = cycle.started_at
    if start is None or now - start < timedelta(hours=NO_NEW_HOURS):
        return None
    text = (
        f"⚠️ <b>No new jobs for {_hours(now - start)} h</b>, although searches ran. The searches may be too "
        "narrow, or the boards only return jobs seen before. /preview shows the searches."
    )
    return Problem(KEY_NO_NEW, text, "✅ New jobs are coming in again.")


def _board_problem(board: str, scraping: Sequence[CycleRecord], now: datetime) -> Optional[Problem]:
    streak: List[CycleRecord] = []
    for cycle in reversed(scraping):
        counts = cycle.board(board)
        if counts is None or counts.calls == 0:
            continue  # this cycle did not call the board
        if not counts.all_failed:
            break
        streak.append(cycle)
    if not streak or now - streak[-1].started_at < timedelta(hours=BOARD_FAILED_HOURS):
        return None
    reasons = _reason_text(streak, board)
    text = f"⚠️ <b>{esc(board)}: every search failed for {_hours(now - streak[-1].started_at)} h</b>"
    if reasons:
        text += f" ({reasons})"
    text += ". The other boards still work."
    return Problem(BOARD_PREFIX + board, text, f"✅ {esc(board)} works again.")


def _ai_problem(cycles: Sequence[CycleRecord], backlog: int) -> Tuple[Optional[Problem], bool]:
    """The AI problem (if any) and whether any cycle could judge the providers."""
    judged = [c for c in cycles if c.ai_state != AI_IDLE]
    if not judged:
        return None, False
    streak = []
    for cycle in reversed(judged):
        if cycle.ai_state not in (AI_DOWN, AI_NO_KEY):
            break
        streak.append(cycle)
    if len(streak) < AI_DOWN_RUNS:
        return None, True
    if streak[0].ai_state == AI_NO_KEY:
        text = (
            "⚠️ <b>No LLM key is configured.</b> New jobs are not scored. Add NVIDIA_API_KEY, or "
            "OPENROUTER_API_KEY with OPENROUTER_MODELS, to .env and restart the bot."
        )
    else:
        text = (
            f"⚠️ <b>No AI provider answered in the last {len(streak)} runs.</b> {backlog} jobs are waiting to be "
            "scored; they are kept and scored once a provider answers again."
        )
    return Problem(KEY_AI, text, "✅ Jobs are being scored again."), True


def detect_problems(cycles: Sequence[CycleRecord], now: datetime, backlog: int) -> Detection:
    """Problems shown by ``cycles`` (oldest first, at least the last day or two); ``backlog`` = unscored jobs."""
    active: Dict[str, Problem] = {}
    scraping = [c for c in cycles if c.scraped]
    searches_decided = bool(cycles) and cycles[-1].scraped
    decided_boards: FrozenSet[str] = frozenset()
    if searches_decided:
        latest = cycles[-1]
        decided_boards = frozenset(name for name, counts in latest.boards if counts.calls > 0)
        searches = _searches_problem(scraping)
        if searches is not None:
            active[KEY_SEARCHES] = searches
        else:
            no_new = _no_new_problem(cycles, now)
            if no_new is not None:
                active[KEY_NO_NEW] = no_new
            for board in sorted(decided_boards):
                problem = _board_problem(board, scraping, now)
                if problem is not None:
                    active[problem.key] = problem
    ai, ai_decided = _ai_problem(cycles, backlog)
    if ai is not None:
        active[KEY_AI] = ai
    return Detection(active, searches_decided, decided_boards, ai_decided)


class ProblemTracker:
    """The problems alerted in this process (in memory: a restart alerts a lasting problem again)."""

    def __init__(self) -> None:
        self._alerted: Dict[str, Problem] = {}

    def changes(self, detection: Detection) -> Tuple[List[Problem], List[Problem]]:
        """``(new problems to alert, alerted problems that are gone)``; undecided keys change nothing."""
        new = [p for key, p in detection.active.items() if key not in self._alerted]
        gone = [
            p for key, p in self._alerted.items() if key not in detection.active and detection.is_decided(key)
        ]
        return new, gone

    def mark_alerted(self, problem: Problem) -> None:
        self._alerted[problem.key] = problem

    def mark_recovered(self, key: str) -> None:
        self._alerted.pop(key, None)


def find_gaps(
    cycles: Sequence[CycleRecord], since: datetime, now: datetime, interval_hours: float
) -> List[Tuple[datetime, Optional[datetime]]]:
    """Stretches without any cycle that reach into the window: ``(start, end)``, end None = up to now.

    ``cycles`` are oldest first and include the last cycle before ``since`` (so a gap that started before the
    window is seen). A stretch counts when it is longer than ``GAP_FACTOR`` scrape intervals. No cycles at all
    means nothing is known, so no gap is reported.
    """
    limit = timedelta(hours=GAP_FACTOR * max(interval_hours, 0.5))
    gaps: List[Tuple[datetime, Optional[datetime]]] = []
    for previous, current in zip(cycles, cycles[1:]):
        if current.started_at - previous.ended_at > limit and current.started_at > since:
            gaps.append((previous.ended_at, current.started_at))
    if cycles and now - cycles[-1].ended_at > limit:
        gaps.append((cycles[-1].ended_at, None))
    return gaps
