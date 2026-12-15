"""Per-job feedback: the only code that touches ``sent_messages``, ``job_feedback`` and ``feedback_asks``.

``sent_messages`` maps a delivered alert or digest message (``chat_id``, ``message_id``) to the jobs on it, one
row per digest item, so a reply to the message is read as feedback on that job. It is written by the notifier
(the daemon's cycle thread for WOW alerts, the digest's executor thread for digests) and kept 30 days.

``job_feedback`` holds one verdict per (job, member): a new verdict replaces the old one together with its
reason and note; the same verdict again changes nothing. ``note`` is masked text (the caller masks it) capped at
``MAX_NOTE_CHARS``; it is never logged. Rows are kept 60 days (nothing reads older ones). Every write is a
single statement or one ``BEGIN IMMEDIATE`` transaction, so the poller thread (buttons, ``/feedback clear``) and
the conversation worker (a reply classified by the model) can both write without a read-modify-write race.

``feedback_asks`` remembers when a reason last led to a proposal, so the same reason is asked at most once per
7 days (``claim_ask`` is a compare-and-set; ``release_ask`` undoes a claim whose proposal never reached the
user). Removals of user text use ``secure_delete`` and a best-effort WAL checkpoint, like the conversation tables.
Times are epoch seconds.
"""
import logging
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Dict, Generator, Iterable, List, Optional, Sequence, Tuple

from src.storage.db import Database

logger = logging.getLogger(__name__)

VERDICTS = ("up", "down")
REASON_CODES = ("wrong_role", "location", "language", "seniority", "requirements", "other")
MESSAGE_KINDS = ("wow", "digest")
MAX_NOTE_CHARS = 300
DAY_SECONDS = 86400.0
SENT_KEEP_DAYS = 30
FEEDBACK_KEEP_DAYS = 60
EXAMPLE_WINDOW_DAYS = 60  # feedback shown to the evaluator
PROPOSAL_WINDOW_DAYS = 14  # 👎 counted towards a proposal
PROPOSAL_MIN_DOWNS = 3
ASK_COOLDOWN_DAYS = 7


@dataclass(frozen=True)
class SentItem:
    item_no: int
    job_id: int
    kind: str  # "wow" or "digest"


@dataclass(frozen=True)
class Feedback:
    job_id: int
    user_id: int
    verdict: str  # "up" or "down"
    reason_code: Optional[str]
    note: Optional[str]
    created_at: float


@dataclass(frozen=True)
class FeedbackItem:
    """A feedback row with the job's title and company (for prompts, proposals and ``/feedback``)."""

    feedback: Feedback
    title: str
    company: str


def _feedback(row: Any) -> Feedback:
    return Feedback(
        job_id=int(row["job_id"]),
        user_id=int(row["user_id"]),
        verdict=row["verdict"],
        reason_code=row["reason_code"],
        note=row["note"],
        created_at=float(row["created_at"]),
    )


def _item(row: Any) -> FeedbackItem:
    return FeedbackItem(_feedback(row), row["title"] or "", row["company"] or "")


def _clip_note(note: Optional[str]) -> Optional[str]:
    if note is None:
        return None
    note = " ".join(str(note).split())[:MAX_NOTE_CHARS].strip()
    return note or None


def _check(verdict: str, reason: Optional[str]) -> None:
    if verdict not in VERDICTS:
        raise ValueError("unknown verdict")
    if reason is not None and reason not in REASON_CODES:
        raise ValueError("unknown reason code")


_FEEDBACK_COLUMNS = "f.job_id, f.user_id, f.verdict, f.reason_code, f.note, f.created_at"


class FeedbackStore:
    def __init__(self, db: Database):
        self._db = db

    @contextmanager
    def _conn(self) -> Generator[Any, None, None]:
        with self._db._get_connection() as conn:
            conn.execute("PRAGMA secure_delete = ON;")
            yield conn

    def _scrub(self) -> None:
        """Best-effort WAL checkpoint after a removal of user text; never raises."""
        try:
            with self._conn() as conn:
                conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        except Exception as exc:
            logger.debug("wal checkpoint skipped: %s", type(exc).__name__)

    # --- sent messages ------------------------------------------------------------------------

    def record_sent(
        self, chat_id: int, message_id: int, items: Iterable[Tuple[int, int]], kind: str, now: float
    ) -> None:
        """Remember that ``message_id`` in ``chat_id`` shows ``items`` (``(item_no, job_id)`` pairs)."""
        if kind not in MESSAGE_KINDS:
            raise ValueError("unknown message kind")
        rows = [(int(chat_id), int(message_id), int(job), int(no), kind, float(now)) for no, job in items]
        if not rows:
            return
        with self._conn() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO sent_messages (chat_id, message_id, job_id, item_no, kind, sent_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )

    def lookup(self, chat_id: int, message_id: int) -> List[SentItem]:
        """The jobs shown on a message, by item number (empty: not an alert or digest message)."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT item_no, job_id, kind FROM sent_messages WHERE chat_id = ? AND message_id = ? "
                "ORDER BY item_no",
                (chat_id, message_id),
            ).fetchall()
        return [SentItem(int(r["item_no"]), int(r["job_id"]), r["kind"]) for r in rows]

    def delete_chat(self, chat_id: int) -> int:
        """Forget the messages sent to one chat (a member was removed)."""
        with self._conn() as conn:
            return conn.execute("DELETE FROM sent_messages WHERE chat_id = ?", (chat_id,)).rowcount

    # --- feedback -----------------------------------------------------------------------------

    def get(self, job_id: int, user_id: int) -> Optional[Feedback]:
        with self._conn() as conn:
            row = conn.execute(
                f"SELECT {_FEEDBACK_COLUMNS} FROM job_feedback f WHERE f.job_id = ? AND f.user_id = ?",
                (job_id, user_id),
            ).fetchone()
        return _feedback(row) if row is not None else None

    def get_many(self, job_ids: Sequence[int], user_id: int) -> Dict[int, Feedback]:
        ids = sorted({int(j) for j in job_ids})
        if not ids:
            return {}
        marks = ", ".join("?" for _ in ids)
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT {_FEEDBACK_COLUMNS} FROM job_feedback f WHERE f.user_id = ? AND f.job_id IN ({marks})",
                (user_id, *ids),
            ).fetchall()
        return {int(r["job_id"]): _feedback(r) for r in rows}

    def save(
        self,
        job_id: int,
        user_id: int,
        verdict: str,
        now: float,
        *,
        reason: Optional[str] = None,
        note: Optional[str] = None,
        keep_details: bool = True,
    ) -> Tuple[Optional[Feedback], Optional[Feedback]]:
        """Store a verdict; ``(before, after)``. A different verdict replaces the row (reason and note included).

        The same verdict keeps the stored reason and note unless new ones are given (``keep_details``: a button
        press or a reply that names no reason does not erase one given earlier); when nothing changes the row
        (and its time) is left alone and ``after == before``. Raises ``ValueError`` for an unknown verdict or
        reason; a job that no longer exists raises ``sqlite3.IntegrityError``."""
        _check(verdict, reason)
        note = _clip_note(note)
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT {_FEEDBACK_COLUMNS} FROM job_feedback f WHERE f.job_id = ? AND f.user_id = ?",
                (job_id, user_id),
            ).fetchone()
            before = _feedback(row) if row is not None else None
            if before is not None and before.verdict == verdict and keep_details:
                reason = reason if reason is not None else before.reason_code
                note = note if note is not None else before.note
            if before is not None and (before.verdict, before.reason_code, before.note) == (verdict, reason, note):
                return before, before
            conn.execute(
                "INSERT INTO job_feedback (job_id, user_id, verdict, reason_code, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(job_id, user_id) DO UPDATE SET verdict = excluded.verdict, "
                "reason_code = excluded.reason_code, note = excluded.note, created_at = excluded.created_at",
                (job_id, user_id, verdict, reason, note, float(now)),
            )
            after = Feedback(int(job_id), int(user_id), verdict, reason, note, float(now))
        if before is not None and before.note and before.note != note:
            self._scrub()  # an older note was overwritten
        return before, after

    def count_down(self, reason: str, since: float) -> int:
        """Distinct jobs given 👎 for ``reason`` since ``since`` (by any member)."""
        with self._conn() as conn:
            return int(conn.execute(
                "SELECT COUNT(DISTINCT job_id) FROM job_feedback WHERE verdict = 'down' AND reason_code = ? "
                "AND created_at >= ?",
                (reason, since),
            ).fetchone()[0])

    def _items(self, where: str, params: tuple, limit: int) -> List[FeedbackItem]:
        with self._conn() as conn:
            rows = conn.execute(
                f"SELECT {_FEEDBACK_COLUMNS}, j.title, j.company FROM job_feedback f JOIN jobs j ON j.id = f.job_id "
                f"WHERE {where} ORDER BY f.created_at DESC, f.id DESC LIMIT ?",
                (*params, int(limit)),
            ).fetchall()
        return [_item(r) for r in rows]

    def down_examples(self, reason: str, since: float, limit: int = 10) -> List[FeedbackItem]:
        """The newest 👎 for ``reason`` since ``since``, one per job."""
        items = self._items(
            "f.verdict = 'down' AND f.reason_code = ? AND f.created_at >= ?", (reason, since), limit * 5
        )
        return _one_per_job(items)[:limit]

    def examples(self, since: float, per_verdict: int = 8) -> List[FeedbackItem]:
        """Up to ``per_verdict`` 👍 and as many 👎 since ``since``, newest first, one per job (the newest)."""
        items = _one_per_job(self._items("f.created_at >= ?", (since,), per_verdict * 2 * 5))
        ups = [i for i in items if i.feedback.verdict == "up"][:per_verdict]
        downs = [i for i in items if i.feedback.verdict == "down"][:per_verdict]
        return sorted(ups + downs, key=lambda i: i.feedback.created_at, reverse=True)

    def recent(self, user_id: int, limit: int = 10) -> List[FeedbackItem]:
        return self._items("f.user_id = ?", (user_id,), limit)

    def counts(self, user_id: int, since: float) -> Dict[Tuple[str, Optional[str]], int]:
        """``(verdict, reason) -> count`` of one member's feedback since ``since``."""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT verdict, reason_code, COUNT(*) AS n FROM job_feedback WHERE user_id = ? AND created_at >= ? "
                "GROUP BY verdict, reason_code",
                (user_id, since),
            ).fetchall()
        return {(r["verdict"], r["reason_code"]): int(r["n"]) for r in rows}

    def clear_user(self, user_id: int) -> int:
        """Remove every feedback row of one member; how many were removed."""
        with self._conn() as conn:
            count = conn.execute("DELETE FROM job_feedback WHERE user_id = ?", (user_id,)).rowcount
        self._scrub()
        return int(count)

    # --- proposals ----------------------------------------------------------------------------

    def claim_ask(self, reason: str, now: float, cooldown_seconds: float = ASK_COOLDOWN_DAYS * DAY_SECONDS) -> bool:
        """Atomically record that ``reason`` is asked now, unless it was asked within ``cooldown_seconds``."""
        with self._conn() as conn:
            cursor = conn.execute(
                "INSERT INTO feedback_asks (reason_code, asked_at) VALUES (?, ?) ON CONFLICT(reason_code) "
                "DO UPDATE SET asked_at = excluded.asked_at WHERE feedback_asks.asked_at <= ?",
                (reason, float(now), float(now) - cooldown_seconds),
            )
            return cursor.rowcount == 1

    def release_ask(self, reason: str, asked_at: float) -> None:
        """Undo the claim made at ``asked_at`` (a newer claim is left alone)."""
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM feedback_asks WHERE reason_code = ? AND asked_at = ?", (reason, float(asked_at))
            )

    # --- retention ----------------------------------------------------------------------------

    def prune(self, now: float) -> Dict[str, int]:
        """Drop sent messages older than 30 days, feedback older than 60 and stale proposal stamps."""
        with self._conn() as conn:
            sent = conn.execute(
                "DELETE FROM sent_messages WHERE sent_at < ?", (now - SENT_KEEP_DAYS * DAY_SECONDS,)
            ).rowcount
            feedback = conn.execute(
                "DELETE FROM job_feedback WHERE created_at < ?", (now - FEEDBACK_KEEP_DAYS * DAY_SECONDS,)
            ).rowcount
            asks = conn.execute(
                "DELETE FROM feedback_asks WHERE asked_at < ?", (now - ASK_COOLDOWN_DAYS * DAY_SECONDS,)
            ).rowcount
        if feedback:
            self._scrub()
        return {"sent_messages": int(sent), "feedback": int(feedback), "asks": int(asks)}

    def clear_all(self) -> None:
        """Forget every sent message, feedback row and proposal stamp (unpair and a new pairing)."""
        with self._conn() as conn:
            for table in ("sent_messages", "job_feedback", "feedback_asks"):
                conn.execute(f"DELETE FROM {table}")
        self._scrub()


def _one_per_job(items: Sequence[FeedbackItem]) -> List[FeedbackItem]:
    seen: set = set()
    out: List[FeedbackItem] = []
    for item in items:
        if item.feedback.job_id in seen:
            continue
        seen.add(item.feedback.job_id)
        out.append(item)
    return out
