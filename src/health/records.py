"""One ``CycleRecord`` per daemon cycle (table ``cycle_log``), plus the helpers to store and read it.

Times are timezone-aware UTC datetimes in memory and ISO strings in the database. ``boards`` holds the per-board
call counts and problem reasons of the cycle (JSON in the database); a malformed value reads as no boards.
"""
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

AI_OK = "ok"  # the batch scored at least one job and was not stopped by an outage
AI_DOWN = "down"  # every provider was unavailable (the batch stopped)
AI_NO_KEY = "no_key"  # no LLM provider is configured, so nothing can be scored
AI_IDLE = "idle"  # nothing was scored (empty queue, shutdown, busy profile): says nothing about the providers

SKIP_PAUSED = "paused"
SKIP_NO_PROFILE = "no_profile"
SKIP_PROFILE_ERROR = "profile_error"
SKIP_DB_BUSY = "db_busy"
SKIP_NO_QUERIES = "no_queries"

CYCLE_LOG_KEEP_DAYS = 30


@dataclass(frozen=True)
class BoardCounts:
    """Calls of one board in one cycle; ``reasons`` = ``(reason, count)`` of its problems, first seen first."""

    ok: int = 0
    empty: int = 0
    failed: int = 0
    reasons: Tuple[Tuple[str, int], ...] = ()

    @property
    def calls(self) -> int:
        return self.ok + self.empty + self.failed

    @property
    def all_failed(self) -> bool:
        return self.failed > 0 and self.ok + self.empty == 0


@dataclass(frozen=True)
class CycleRecord:
    """What one daemon cycle did. ``skip_reason`` is None when the cycle had searches to run."""

    started_at: datetime
    ended_at: datetime
    skip_reason: Optional[str] = None
    calls_ok: int = 0
    calls_empty: int = 0
    calls_failed: int = 0
    boards: Tuple[Tuple[str, BoardCounts], ...] = ()
    new_jobs: int = 0  # new postings that went to the evaluation queue
    prefiltered: int = 0  # new postings dropped before scoring
    evaluated: int = 0
    wow_sent: int = 0
    ai_state: str = AI_IDLE
    error: Optional[str] = None

    @property
    def calls(self) -> int:
        return self.calls_ok + self.calls_empty + self.calls_failed

    @property
    def scraped(self) -> bool:
        """Searches ran in this cycle (a skipped cycle or one whose boards were all skipped did not search)."""
        return self.skip_reason is None and self.calls > 0

    @property
    def all_failed(self) -> bool:
        return self.calls_failed > 0 and self.calls_ok + self.calls_empty == 0

    @property
    def total_new(self) -> int:
        return self.new_jobs + self.prefiltered

    def board(self, name: str) -> Optional[BoardCounts]:
        for board, counts in self.boards:
            if board == name:
                return counts
        return None


def utc_iso(moment: datetime) -> str:
    """An aware datetime as a UTC ISO string (a naive one is taken as UTC)."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def parse_utc(text: Any) -> Optional[datetime]:
    """A stored time (ISO, or SQLite's ``YYYY-MM-DD HH:MM:SS``, both UTC) as an aware UTC datetime."""
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def boards_to_json(boards: Tuple[Tuple[str, BoardCounts], ...]) -> str:
    return json.dumps(
        {
            name: {"ok": c.ok, "empty": c.empty, "failed": c.failed, "reasons": [[r, n] for r, n in c.reasons]}
            for name, c in boards
        },
        ensure_ascii=False,
    )


def boards_from_json(text: Optional[str]) -> Tuple[Tuple[str, BoardCounts], ...]:
    """The stored board counts; anything malformed is left out (a health report must never fail on it)."""
    if not text:
        return ()
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return ()
    if not isinstance(data, dict):
        return ()
    boards = []
    for name, raw in data.items():
        if not isinstance(name, str) or not isinstance(raw, dict):
            continue
        reasons = []
        for item in raw.get("reasons") or ():
            if isinstance(item, list) and len(item) == 2 and isinstance(item[0], str):
                reasons.append((item[0], _int(item[1])))
        boards.append(
            (name, BoardCounts(_int(raw.get("ok")), _int(raw.get("empty")), _int(raw.get("failed")), tuple(reasons)))
        )
    return tuple(boards)


def record_from_row(row: Dict[str, Any]) -> Optional[CycleRecord]:
    """A ``cycle_log`` row as a record; None when its times cannot be read."""
    started, ended = parse_utc(row.get("started_at")), parse_utc(row.get("ended_at"))
    if started is None or ended is None:
        return None
    return CycleRecord(
        started_at=started,
        ended_at=ended,
        skip_reason=row.get("skip_reason"),
        calls_ok=_int(row.get("calls_ok")),
        calls_empty=_int(row.get("calls_empty")),
        calls_failed=_int(row.get("calls_failed")),
        boards=boards_from_json(row.get("boards")),
        new_jobs=_int(row.get("new_jobs")),
        prefiltered=_int(row.get("prefiltered")),
        evaluated=_int(row.get("evaluated")),
        wow_sent=_int(row.get("wow_sent")),
        ai_state=row.get("ai_state") or AI_IDLE,
        error=row.get("error"),
    )
