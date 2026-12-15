import hashlib
import html
import json
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Sequence, Set, Tuple

from src.health.records import (
    CYCLE_LOG_KEEP_DAYS,
    CycleRecord,
    boards_to_json,
    record_from_row,
    utc_iso,
)
from src.storage.migrations import apply_migrations, ensure_column
from src.storage.models import JobEvaluationResult, JobPosting, ScrapeRun


# --- Dedup normalization -----------------------------------------------------------------------
#
# Design: exact equality of *normalized* fields, never fuzzy matching. Each rule below only removes
# text that is noise for identity (casing, diacritics, punctuation, legal forms, regional-branch
# words, connector words, location granularity) and never text that distinguishes two roles
# (title specialisations, seniority, language variants, other cities).

_EXTRA_FOLD = str.maketrans({"ł": "l", "đ": "d", "ø": "o", "æ": "ae", "œ": "oe", "ß": "ss", "ı": "i"})

# Gender markers such as "(m/w/d)", "(K/M)", "(all genders)"; only these parentheticals are dropped from titles.
_GENDER_PARTS = {"m", "f", "w", "d", "k", "x", "h", "gn", "nb", "inni", "divers", "diverse"}
_GENDER_PAREN_RE = re.compile(r"\(\s*([a-z]+(?:\s*[/,]\s*[a-z]+)*|all genders)\s*\)")

# Legal-form suffixes, matched only at the END of a company name (as token sequences).
_LEGAL_SUFFIXES = (
    ("sp", "z", "oo"), ("sp", "z", "o", "o"), ("sp", "k"), ("sp", "j"), ("spolka", "akcyjna"),
    ("sa",), ("inc",), ("llc",), ("ltd",), ("limited",), ("gmbh",), ("ag",), ("plc",), ("corp",),
    ("bv",), ("nv",), ("srl",), ("spa",), ("co",),
)
# Regional-branch / group descriptor words, stripped from the END of a company name only
# (never when they would be the whole name).
_COMPANY_DESCRIPTORS = {"polska", "poland", "international", "global", "group", "europe", "deutschland"}

# Connector words dropped from titles. "i" (Polish "and") is only dropped BETWEEN two other words so a
# trailing level such as "Analyst I" keeps its meaning.
_TITLE_CONNECTORS = {"and", "und"}

_REMOTE_MARKERS = ("remote", "hybrid", "anywhere", "worldwide")
_LOCATION_AREA_RE = re.compile(r"\s+(?:(?:metropolitan|metro)(?:\s+(?:area|region))?|area)$")


def _fold(text: Optional[str]) -> str:
    """Lowercase, unescape HTML entities and fold diacritics."""
    if not text:
        return ""
    s = html.unescape(text).lower().translate(_EXTRA_FOLD)
    s = unicodedata.normalize("NFKD", s)
    return "".join(c for c in s if not unicodedata.combining(c))


def _tokens(s: str) -> List[str]:
    """Collapse dotted abbreviations (s.a. -> sa), turn punctuation into spaces, split."""
    s = re.sub(r"\b(\w)\.", r"\1", s)
    s = re.sub(r"[^\w\s]", " ", s)
    return s.split()


def _normalize_company(text: Optional[str]) -> str:
    s = re.sub(r"\([^)]*\)", " ", _fold(text))
    tokens = _tokens(s)
    changed = True
    while changed and len(tokens) > 1:
        changed = False
        for suffix in _LEGAL_SUFFIXES:
            n = len(suffix)
            if len(tokens) > n and tuple(tokens[-n:]) == suffix:
                tokens = tokens[:-n]
                changed = True
                break
        if not changed and len(tokens) > 1 and tokens[-1] in _COMPANY_DESCRIPTORS:
            tokens = tokens[:-1]
            changed = True
    return " ".join(tokens)


def _drop_gender_markers(match: "re.Match[str]") -> str:
    body = match.group(1)
    if body == "all genders":
        return " "
    parts = [p.strip() for p in re.split(r"[/,]", body)]
    return " " if all(p in _GENDER_PARTS for p in parts) else match.group(0)


def _normalize_title(text: Optional[str]) -> str:
    s = _GENDER_PAREN_RE.sub(_drop_gender_markers, _fold(text))
    tokens = _tokens(s)
    kept = [
        t for i, t in enumerate(tokens)
        if t not in _TITLE_CONNECTORS and not (t == "i" and 0 < i < len(tokens) - 1)
    ]
    return " ".join(kept)


def _normalize_location(text: Optional[str]) -> str:
    s = _fold(text)
    if any(marker in s for marker in _REMOTE_MARKERS):
        # "Remote Poland" vs "Remote Germany" are different postings: keep the whole string.
        return " ".join(_tokens(s))
    city = s.split(",")[0].strip()
    stripped = _LOCATION_AREA_RE.sub("", city)
    return " ".join(_tokens(stripped or city))


def compute_dedup_hash(company: str, title: str, location: str) -> str:
    """Deterministic SHA-256 over normalized company, title and location.

    Same posting scraped twice with a regional company suffix, a connector word in the title or a
    different location granularity (city vs "City Metropolitan Area" vs "City, Region, Country")
    hashes identically; different roles or different cities never do.
    """
    payload = (
        f"{_normalize_company(company)}:{_normalize_title(title)}:{_normalize_location(location)}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


_SQL_CHUNK = 500  # bound parameters per statement (SQLite's default limit is far above this)
STALE_PENDING_DAYS = 7  # pending digest items older than this expire (``expire_stale_pending_jobs``)


@dataclass(frozen=True)
class DroppedJob:
    """A pre-filtered posting, for the ``/dropped`` view; ``rule_key`` is None for legacy rows and stubs."""

    id: int
    title: str
    company: str
    site: str
    reason: Optional[str]
    rule_key: Optional[str]
    created_at: Optional[datetime]


@dataclass(frozen=True)
class QueryKeyRuns:
    """Scrape runs of one ``query_key`` (``<query_id>|<board>``) in a window, for the ``/stats`` view.

    ``ok``, ``empty`` and ``failed`` are exclusive: a run that failed (outcome or status) counts only as failed.
    """

    query_key: str
    calls: int
    ok: int
    empty: int
    failed: int
    new_jobs: int


@dataclass(frozen=True)
class WindowJobCounts:
    """Jobs of the morning message's window (``since`` up to now); ``backlog`` is the whole unscored queue.

    ``new_jobs``: postings first saved in the window (``dropped`` of them were pre-filtered). ``scored``: rows
    evaluated in the window, of which ``reached`` scored at or above the digest threshold, ``hard_rejects`` hit
    a dealbreaker and ``not_core`` were flagged as not a core role. ``already_sent``: WOW alerts and digest
    items sent in the window.
    """

    new_jobs: int
    dropped: int
    scored: int
    reached: int
    hard_rejects: int
    not_core: int
    already_sent: int
    backlog: int


def _opt_bool(val: Any) -> Optional[bool]:
    return None if val is None else bool(val)


def _opt_str(val: Any) -> Optional[str]:
    return val if isinstance(val, str) else None


def _json_list(val: Any) -> List[Any]:
    """A stored JSON list; NULL, damaged JSON or another JSON type read as ``[]``."""
    if not val:
        return []
    try:
        decoded = json.loads(val)
    except (TypeError, ValueError):
        return []
    return decoded if isinstance(decoded, list) else []


def fact_dicts(items: Any) -> List[Dict[str, Any]]:
    """Required-language facts (pydantic models or dicts) as plain dicts."""
    out: List[Dict[str, Any]] = []
    for item in items if isinstance(items, list) else []:
        if hasattr(item, "model_dump"):
            out.append(item.model_dump())
        elif isinstance(item, dict):
            out.append(dict(item))
    return out


# Verdict and cause columns ``apply_rebucket`` may write (a whitelist: the names go into the SQL text).
REBUCKET_COLUMNS = (
    "eval_location_verdict", "eval_location_reason", "eval_language_verdict", "eval_language_checks",
    "eval_reject_cause",
)


def _parse_dt(val: Any) -> Optional[datetime]:
    if not val:
        return None
    if isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(val)
    except (ValueError, TypeError):
        return None


_ensure_column = ensure_column  # legacy name; tests import it from here


class Database:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _get_connection(self) -> Generator[sqlite3.Connection, None, None]:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000;")
        # Switching a fresh file to WAL can fail immediately with "database is locked" (the busy
        # handler is not always consulted) when another process is doing the same; retry briefly.
        for attempt in range(50):
            try:
                conn.execute("PRAGMA journal_mode = WAL;")
                break
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 49:
                    conn.close()
                    raise
                time.sleep(0.1)
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init_db(self) -> None:
        with self._get_connection() as conn:
            conn.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedup_hash TEXT UNIQUE NOT NULL,
                site TEXT NOT NULL,
                external_id TEXT,
                job_url TEXT NOT NULL,
                job_url_direct TEXT,
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                location TEXT NOT NULL,
                job_type TEXT,
                date_posted TEXT,
                salary_min REAL,
                salary_max REAL,
                salary_currency TEXT,
                salary_interval TEXT,
                description TEXT NOT NULL,
                is_remote INTEGER NOT NULL DEFAULT 0,

                pre_filtered INTEGER NOT NULL DEFAULT 0,
                pre_filter_reason TEXT,

                eval_status TEXT NOT NULL DEFAULT 'unprocessed',
                eval_score REAL,
                eval_is_wow INTEGER DEFAULT 0,
                eval_summary_uk TEXT,
                eval_reasoning TEXT,
                eval_languages TEXT,
                eval_pros TEXT,
                eval_cons TEXT,
                eval_error TEXT,
                evaluated_at TEXT,
                eval_model TEXT,
                eval_attempts INTEGER NOT NULL DEFAULT 0,

                notification_status TEXT NOT NULL DEFAULT 'pending',
                instant_sent_at TEXT,
                digest_sent_at TEXT,

                created_at TEXT NOT NULL DEFAULT (DATETIME('now')),
                updated_at TEXT NOT NULL DEFAULT (DATETIME('now'))
            );
            """)
            _ensure_column(conn, "jobs", "eval_model", "TEXT")
            _ensure_column(conn, "jobs", "eval_attempts", "INTEGER NOT NULL DEFAULT 0")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_dedup_hash ON jobs(dedup_hash);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_eval_status ON jobs(eval_status);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_notif_status ON jobs(notification_status);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_eval_score ON jobs(eval_score);")

            conn.execute("""
            CREATE TABLE IF NOT EXISTS scrape_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_time TEXT NOT NULL DEFAULT (DATETIME('now')),
                board TEXT NOT NULL,
                query TEXT NOT NULL,
                jobs_found INTEGER NOT NULL DEFAULT 0,
                new_jobs_saved INTEGER NOT NULL DEFAULT 0,
                duration_sec REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                error_message TEXT
            );
            """)
            apply_migrations(conn)
            conn.commit()

    def save_job(self, job: JobPosting) -> Tuple[int, bool]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM jobs WHERE dedup_hash = ?", (job.dedup_hash,))
            row = cursor.fetchone()
            if row:
                job.id = row["id"]
                return row["id"], False

            cursor.execute("""
            INSERT INTO jobs (
                dedup_hash, site, external_id, job_url, job_url_direct,
                title, company, location, job_type, date_posted,
                salary_min, salary_max, salary_currency, salary_interval,
                description, is_remote, pre_filtered, pre_filter_reason, pre_filter_rule,
                eval_status, eval_score, eval_is_wow, eval_summary_uk,
                eval_reasoning, eval_languages, eval_pros, eval_cons,
                eval_error, evaluated_at, eval_model, eval_attempts,
                notification_status, instant_sent_at, digest_sent_at,
                source_query, remote_status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                job.dedup_hash, job.site, job.external_id, job.job_url, job.job_url_direct,
                job.title, job.company, job.location, job.job_type, job.date_posted,
                job.salary_min, job.salary_max, job.salary_currency, job.salary_interval,
                job.description, int(job.is_remote), int(job.pre_filtered), job.pre_filter_reason,
                job.pre_filter_rule,
                job.eval_status, job.eval_score, int(job.eval_is_wow), job.eval_summary_uk,
                job.eval_reasoning,
                json.dumps(job.eval_languages, ensure_ascii=False) if job.eval_languages else None,
                json.dumps(job.eval_pros, ensure_ascii=False) if job.eval_pros else None,
                json.dumps(job.eval_cons, ensure_ascii=False) if job.eval_cons else None,
                job.eval_error,
                job.evaluated_at.isoformat() if job.evaluated_at else None,
                job.eval_model if isinstance(job.eval_model, str) else None,
                int(job.eval_attempts or 0),
                job.notification_status,
                job.instant_sent_at.isoformat() if job.instant_sent_at else None,
                job.digest_sent_at.isoformat() if job.digest_sent_at else None,
                job.source_query,
                job.remote_status or "unverified",
            ))
            conn.commit()
            new_id = cursor.lastrowid
            job.id = new_id
            return new_id, True

    def get_job_by_id(self, job_id: int) -> Optional[JobPosting]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
            row = cursor.fetchone()
            if not row:
                return None
            return self._row_to_job(row)

    def get_job_by_hash(self, dedup_hash: str) -> Optional[JobPosting]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM jobs WHERE dedup_hash = ?", (dedup_hash,))
            row = cursor.fetchone()
            if not row:
                return None
            return self._row_to_job(row)

    def get_unprocessed_jobs(self, limit: int = 50) -> List[JobPosting]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM jobs WHERE eval_status = 'unprocessed' AND pre_filtered = 0 ORDER BY id ASC LIMIT ?",
                (limit,)
            )
            return [self._row_to_job(r) for r in cursor.fetchall()]

    def count_unprocessed_jobs(self) -> int:
        """All rows ``get_unprocessed_jobs`` would return without a limit (same WHERE)."""
        with self._get_connection() as conn:
            return int(
                conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE eval_status = 'unprocessed' AND pre_filtered = 0"
                ).fetchone()[0]
            )

    def update_evaluation(
        self,
        job_id: int,
        eval_result: JobEvaluationResult,
        notification_status: Optional[str] = None,
    ) -> None:
        now_str = datetime.now(timezone.utc).isoformat()
        eval_model = eval_result.eval_model if isinstance(eval_result.eval_model, str) else None
        def _opt_int(value: Any) -> Optional[int]:
            return None if value is None else int(bool(value))

        raw_score = getattr(eval_result, "raw_score", None)
        # Facts exist only in fact mode (a work mode set); verdicts and the cause are written every time, so a
        # new evaluation never keeps an old one's values.
        work_mode = _opt_str(getattr(eval_result, "work_mode", None))
        languages = (
            json.dumps(fact_dicts(getattr(eval_result, "required_languages", None)), ensure_ascii=False)
            if work_mode is not None else None
        )
        language_verdict = _opt_str(getattr(eval_result, "language_verdict", None))
        checks = getattr(eval_result, "language_checks", None)
        checks_json = (
            json.dumps([c for c in checks if isinstance(c, dict)] if isinstance(checks, list) else [], ensure_ascii=False)
            if language_verdict is not None else None
        )
        with self._get_connection() as conn:
            conn.execute("""
            UPDATE jobs SET
                eval_status = 'evaluated',
                eval_score = ?,
                eval_is_wow = ?,
                eval_summary_uk = ?,
                eval_reasoning = ?,
                eval_languages = ?,
                eval_pros = ?,
                eval_cons = ?,
                eval_model = ?,
                eval_raw_score = ?,
                eval_is_core_role = ?,
                eval_bonus_flag = ?,
                eval_hard_reject = ?,
                eval_work_mode = ?,
                eval_office_city = ?,
                eval_required_languages = ?,
                eval_location_verdict = ?,
                eval_location_reason = ?,
                eval_language_verdict = ?,
                eval_language_checks = ?,
                eval_reject_cause = ?,
                notification_status = COALESCE(?, notification_status),
                evaluated_at = ?,
                updated_at = ?
            WHERE id = ?
            """, (
                eval_result.score, int(eval_result.is_wow), eval_result.summary, eval_result.reasoning,
                json.dumps(eval_result.language_requirements, ensure_ascii=False),
                json.dumps(eval_result.pros, ensure_ascii=False),
                json.dumps(eval_result.cons, ensure_ascii=False),
                eval_model,
                float(raw_score) if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool) else None,
                _opt_int(getattr(eval_result, "is_core_role", None)),
                _opt_int(getattr(eval_result, "matches_bonus_criteria", None)),
                _opt_int(getattr(eval_result, "hard_reject", None)),
                work_mode,
                _opt_str(getattr(eval_result, "office_city", None)) if work_mode is not None else None,
                languages,
                _opt_str(getattr(eval_result, "location_verdict", None)),
                _opt_str(getattr(eval_result, "location_reason", None)),
                language_verdict,
                checks_json,
                _opt_str(getattr(eval_result, "reject_cause", None)),
                notification_status,
                now_str, now_str, job_id
            ))
            conn.commit()

    def mark_dismissed(self, job_id: int) -> None:
        now_str = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute("""
            UPDATE jobs SET
                notification_status = 'dismissed',
                updated_at = ?
            WHERE id = ?
            """, (now_str, job_id))
            conn.commit()

    def update_eval_failure(self, job_id: int, error_message: str) -> None:
        now_str = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute("""
            UPDATE jobs SET
                eval_status = 'failed',
                eval_error = ?,
                updated_at = ?
            WHERE id = ?
            """, (error_message, now_str, job_id))
            conn.commit()

    def record_eval_attempt(self, job_id: int, error: str, max_attempts: int) -> int:
        """Record a job-specific failed evaluation attempt.

        Increments ``eval_attempts`` and stores the last error. The job stays
        ``unprocessed`` (retried next cycle) until attempts reach ``max_attempts``,
        at which point it becomes ``failed``. Only ``unprocessed`` jobs are touched
        (an already evaluated/failed job is left unchanged). Returns the job's
        attempt count (0 if the job does not exist).
        """
        now_str = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute(
                """
                UPDATE jobs SET
                    eval_attempts = eval_attempts + 1,
                    eval_error = ?,
                    eval_status = CASE WHEN eval_attempts + 1 >= ? THEN 'failed' ELSE eval_status END,
                    updated_at = ?
                WHERE id = ? AND eval_status = 'unprocessed'
                """,
                (error, max_attempts, now_str, job_id),
            )
            row = conn.execute("SELECT eval_attempts FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return int(row["eval_attempts"]) if row else 0

    def get_pending_digest_jobs(self, min_score: float = 6.0, limit: int = 10) -> List[JobPosting]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
            SELECT * FROM jobs
            WHERE eval_status = 'evaluated'
              AND notification_status = 'pending'
              AND eval_score >= ?
            ORDER BY eval_score DESC, id ASC
            LIMIT ?
            """, (min_score, limit))
            return [self._row_to_job(r) for r in cursor.fetchall()]

    def count_pending_digest_jobs(self, min_score: float) -> int:
        """All rows ``get_pending_digest_jobs`` would return without a limit (same WHERE)."""
        with self._get_connection() as conn:
            return int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM jobs
                    WHERE eval_status = 'evaluated'
                      AND notification_status = 'pending'
                      AND eval_score >= ?
                    """,
                    (min_score,),
                ).fetchone()[0]
            )

    def mark_instant_sent(self, job_id: int) -> None:
        now_str = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute("""
            UPDATE jobs SET
                notification_status = 'instant_sent',
                instant_sent_at = ?,
                updated_at = ?
            WHERE id = ?
            """, (now_str, now_str, job_id))
            conn.commit()

    def mark_digest_sent(self, job_ids: List[int]) -> None:
        if not job_ids:
            return
        now_str = datetime.now(timezone.utc).isoformat()
        placeholders = ",".join("?" for _ in job_ids)
        with self._get_connection() as conn:
            conn.execute(f"""
            UPDATE jobs SET
                notification_status = 'digest_sent',
                digest_sent_at = ?,
                updated_at = ?
            WHERE id IN ({placeholders})
            """, [now_str, now_str] + job_ids)
            conn.commit()

    def record_scrape_run(
        self,
        board: str,
        query: str,
        jobs_found: int,
        new_jobs_saved: int,
        duration_sec: float,
        status: str,
        error_message: Optional[str] = None,
        *,
        rows_returned: int = 0,
        prefiltered: int = 0,
        outcome: Optional[str] = None,
        query_key: Optional[str] = None,
    ) -> int:
        now_str = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
            INSERT INTO scrape_runs (
                run_time, board, query, jobs_found, new_jobs_saved,
                duration_sec, status, error_message,
                rows_returned, prefiltered, outcome, query_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                now_str, board, query, jobs_found, new_jobs_saved,
                duration_sec, status, error_message,
                rows_returned, prefiltered, outcome, query_key
            ))
            conn.commit()
            return cursor.lastrowid

    def expire_stale_pending_jobs(self, days: int = STALE_PENDING_DAYS) -> int:
        now_str = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
            UPDATE jobs SET
                notification_status = 'expired_dismissed',
                updated_at = ?
            WHERE notification_status = 'pending'
              AND eval_status = 'evaluated'
              AND datetime(created_at) < datetime('now', '-' || ? || ' days')
            """, (now_str, days))
            conn.commit()
            return cursor.rowcount

    def delete_empty_description_jobs(self, site: str = "linkedin") -> int:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM jobs WHERE lower(site) = lower(?) AND (description IS NULL OR trim(description) = '')",
                (site,),
            )
            conn.commit()
            return cursor.rowcount

    def record_job_hit(self, job_id: int, query_key: str) -> None:
        """Record that ``query_key`` surfaced this job; keeps ``first_seen``, refreshes ``last_seen``."""
        now_str = datetime.now(timezone.utc).isoformat()
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO job_hits (job_id, query_key, first_seen, last_seen) VALUES (?, ?, ?, ?)
                ON CONFLICT(job_id, query_key) DO UPDATE SET last_seen = excluded.last_seen
                """,
                (job_id, query_key, now_str, now_str),
            )

    def get_job_hits(self, job_id: int) -> List[Dict[str, str]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT query_key, first_seen, last_seen FROM job_hits WHERE job_id = ? "
                "ORDER BY first_seen, query_key",
                (job_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_query_key_runs(self, days: int = 7) -> List[QueryKeyRuns]:
        """Per ``query_key`` run counts over the last ``days`` days; skipped boards and keyless runs are left out."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT query_key,
                       COUNT(*) AS calls,
                       SUM(CASE WHEN failed = 0 AND outcome = 'ok' THEN 1 ELSE 0 END) AS ok,
                       SUM(CASE WHEN failed = 0 AND outcome = 'empty' THEN 1 ELSE 0 END) AS empty,
                       SUM(failed) AS failed,
                       SUM(new_jobs_saved) AS new_jobs
                FROM (
                    SELECT query_key, outcome, new_jobs_saved,
                           CASE WHEN outcome = 'failed' OR status = 'failed' THEN 1 ELSE 0 END AS failed
                    FROM scrape_runs
                    WHERE query_key IS NOT NULL
                      AND COALESCE(outcome, '') <> 'skipped'
                      AND datetime(run_time) >= datetime('now', ?)
                )
                GROUP BY query_key
                ORDER BY query_key
                """,
                (f"-{int(days)} days",),
            ).fetchall()
        return [
            QueryKeyRuns(r["query_key"], r["calls"], r["ok"], r["empty"], r["failed"], r["new_jobs"])
            for r in rows
        ]

    def get_relevant_hits(self, days: int, min_score: float) -> List[Tuple[str, int]]:
        """``(query_key, job_id)`` of jobs seen in the last ``days`` days that were evaluated at ``min_score`` or more."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT h.query_key, h.job_id
                FROM job_hits h JOIN jobs j ON j.id = h.job_id
                WHERE j.eval_status = 'evaluated' AND j.eval_score >= ?
                  AND datetime(h.last_seen) >= datetime('now', ?)
                ORDER BY h.query_key, h.job_id
                """,
                (min_score, f"-{int(days)} days"),
            ).fetchall()
        return [(r["query_key"], r["job_id"]) for r in rows]

    def rehash_all(self, dry_run: bool = False) -> Dict[str, int]:
        """Recompute ``dedup_hash`` for every row with the current normalization (idempotent).

        Rows whose new hash collides are one posting seen twice. Per group the keeper is the row that
        already sent an alert (``instant_sent``/``digest_sent``), else an evaluated row, else a row that was not
        pre-filtered (so a legacy stub never beats a full posting), else the oldest (lowest id). The other rows are deleted, EXCEPT further alert-sent rows: those are never deleted;
        they keep a unique filler hash derived from the canonical one ("twins"). Returns counters:
        ``total`` rows scanned, ``rehashed`` rows whose stored hash changed, ``merged`` rows deleted,
        ``kept_twins`` alert-sent rows kept as twins. ``job_hits`` of deleted rows move to the keeper. With ``dry_run`` nothing is written.
        """
        alerted = ("instant_sent", "digest_sent")
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT id, dedup_hash, company, title, location, eval_status, notification_status, pre_filtered "
                "FROM jobs ORDER BY id"
            ).fetchall()
            groups: Dict[str, List[sqlite3.Row]] = {}
            for row in rows:
                groups.setdefault(
                    compute_dedup_hash(row["company"], row["title"], row["location"]), []
                ).append(row)

            deletions: List[int] = []
            merged_into: Dict[int, int] = {}
            targets: Dict[int, str] = {}
            twins = 0
            for canonical, members in groups.items():
                members.sort(key=lambda r: (
                    r["notification_status"] not in alerted,
                    r["eval_status"] != "evaluated",
                    bool(r["pre_filtered"]),
                    r["id"],
                ))
                targets[members[0]["id"]] = canonical
                for extra in members[1:]:
                    if extra["notification_status"] in alerted:
                        twins += 1
                        targets[extra["id"]] = hashlib.sha256(
                            f"{canonical}:twin:{extra['id']}".encode("utf-8")
                        ).hexdigest()
                    else:
                        deletions.append(extra["id"])
                        merged_into[extra["id"]] = members[0]["id"]

            current = {r["id"]: r["dedup_hash"] for r in rows}
            changes = {i: h for i, h in targets.items() if current[i] != h}
            stats = {
                "total": len(rows),
                "rehashed": len(changes),
                "merged": len(deletions),
                "kept_twins": twins,
            }
            if dry_run:
                return stats

            for job_id in deletions:
                # Move the duplicate's per-query hits to the keeper; clashing (job_id, query_key) rows
                # are ignored here and removed by the delete's ON DELETE CASCADE.
                conn.execute(
                    "UPDATE OR IGNORE job_hits SET job_id = ? WHERE job_id = ?",
                    (merged_into[job_id], job_id),
                )
                # Feedback and the messages that showed the duplicate follow it the same way (a member who
                # rated both keeps the keeper's verdict; the clashing row goes with the cascade).
                for table in ("job_feedback", "sent_messages"):
                    conn.execute(
                        f"UPDATE OR IGNORE {table} SET job_id = ? WHERE job_id = ?",
                        (merged_into[job_id], job_id),
                    )
                conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            # Two phases so a new hash can never collide with a not-yet-rewritten old hash (UNIQUE).
            for job_id in changes:
                conn.execute("UPDATE jobs SET dedup_hash = ? WHERE id = ?", (f"rehash-tmp-{job_id}", job_id))
            for job_id, new_hash in changes.items():
                conn.execute("UPDATE jobs SET dedup_hash = ? WHERE id = ?", (new_hash, job_id))
            return stats

    def get_recent_prefiltered(self, limit: int = 20, days: Optional[int] = None) -> List[DroppedJob]:
        """The newest pre-filtered postings, newest first (with ``days``: only those created within it)."""
        sql = "SELECT id, title, company, site, pre_filter_reason, pre_filter_rule, created_at FROM jobs WHERE pre_filtered = 1"
        params: List[Any] = []
        if days is not None:
            sql += " AND datetime(created_at) >= datetime('now', '-' || ? || ' days')"
            params.append(days)
        with self._get_connection() as conn:
            rows = conn.execute(sql + " ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
        return [
            DroppedJob(
                id=r["id"], title=r["title"], company=r["company"], site=r["site"],
                reason=r["pre_filter_reason"], rule_key=r["pre_filter_rule"], created_at=_parse_dt(r["created_at"]),
            )
            for r in rows
        ]

    def get_titles_for_backtest(self, limit: int = 5000) -> List[str]:
        """Titles of the newest stored jobs (non-empty), newest first, for the rule backtest."""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT title FROM jobs WHERE title IS NOT NULL AND TRIM(title) != '' ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [r["title"] for r in rows]

    def get_prefiltered_for_requeue(self, max_age_days: int) -> List[JobPosting]:
        """Pre-filtered rows created within ``max_age_days`` (older ones would expire before any digest)."""
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE pre_filtered = 1 "
                "AND datetime(created_at) >= datetime('now', '-' || ? || ' days') ORDER BY id ASC",
                (max_age_days,),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def count_prefiltered_older_than(self, max_age_days: int) -> int:
        with self._get_connection() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE pre_filtered = 1 "
                "AND datetime(created_at) < datetime('now', '-' || ? || ' days')",
                (max_age_days,),
            ).fetchone()[0]

    def requeue_jobs(self, ids: Sequence[int]) -> int:
        """Return pre-filtered rows to the evaluation queue (one transaction); their dedup hash is kept."""
        if not ids:
            return 0
        now_str = datetime.now(timezone.utc).isoformat()
        revived = 0
        with self._get_connection() as conn:
            for start in range(0, len(ids), _SQL_CHUNK):
                chunk = list(ids[start:start + _SQL_CHUNK])
                marks = ",".join("?" * len(chunk))
                revived += conn.execute(
                    f"""UPDATE jobs SET pre_filtered = 0, pre_filter_reason = NULL, pre_filter_rule = NULL,
                        eval_status = 'unprocessed', notification_status = 'pending', eval_attempts = 0,
                        updated_at = ?
                    WHERE id IN ({marks}) AND pre_filtered = 1""",
                    [now_str, *chunk],
                ).rowcount
            conn.commit()
        return revived

    def get_rebucket_candidates(self, max_age_days: Optional[int] = None) -> List[JobPosting]:
        """Evaluated rows whose bucket may still change (never alerted rows).

        With ``max_age_days`` only rows created within that window: an older row that became ``pending``
        would be expired by the next digest before it could be sent.
        """
        sql = (
            "SELECT * FROM jobs WHERE eval_status = 'evaluated' "
            "AND notification_status IN ('pending', 'dismissed')"
        )
        params: tuple = ()
        if max_age_days is not None:
            sql += " AND datetime(created_at) >= datetime('now', '-' || ? || ' days')"
            params = (max_age_days,)
        with self._get_connection() as conn:
            rows = conn.execute(sql + " ORDER BY id ASC", params).fetchall()
        return [self._row_to_job(r) for r in rows]

    def count_rebucket_older_than(self, max_age_days: int) -> int:
        with self._get_connection() as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM jobs WHERE eval_status = 'evaluated' "
                "AND notification_status IN ('pending', 'dismissed') "
                "AND datetime(created_at) < datetime('now', '-' || ? || ' days')",
                (max_age_days,),
            ).fetchone()[0]

    def apply_rebucket(self, changes: Sequence[Tuple[Any, ...]]) -> int:
        """Write ``(id, score, notification_status[, columns])`` changes in one transaction; returns rows updated.

        ``columns`` (optional) maps verdict and cause columns (``REBUCKET_COLUMNS``) to their new values (the
        language checks as a list, written as JSON; None writes NULL). ``eval_is_wow`` is cleared (a
        re-bucketed row never sends an instant alert) and the status guard in the ``WHERE`` keeps rows that
        were alerted or expired meanwhile untouched. The extracted facts are never changed here.
        """
        return len(self.apply_rebucket_ids(changes))

    def apply_rebucket_ids(self, changes: Sequence[Tuple[Any, ...]]) -> Set[Any]:
        """``apply_rebucket``, returning the ids of the rows actually updated (the status guard may skip some)."""
        if not changes:
            return set()
        prepared = []
        for change in changes:
            job_id, score, status = change[:3]
            columns: Dict[str, Any] = dict(change[3]) if len(change) > 3 and change[3] else {}
            unknown = [name for name in columns if name not in REBUCKET_COLUMNS]
            if unknown:
                raise ValueError(f"apply_rebucket cannot write {len(unknown)} unknown column(s)")
            if columns.get("eval_language_checks") is not None:
                columns["eval_language_checks"] = json.dumps(columns["eval_language_checks"], ensure_ascii=False)
            prepared.append((job_id, score, status, columns))
        now_str = datetime.now(timezone.utc).isoformat()
        updated: Set[Any] = set()
        with self._get_connection() as conn:
            for job_id, score, status, columns in prepared:
                extra = "".join(f", {name} = ?" for name in columns)
                if conn.execute(
                    f"""UPDATE jobs SET eval_score = ?, notification_status = ?, eval_is_wow = 0, updated_at = ?{extra}
                    WHERE id = ? AND eval_status = 'evaluated' AND notification_status IN ('pending', 'dismissed')""",
                    (score, status, now_str, *columns.values(), job_id),
                ).rowcount:
                    updated.add(job_id)
            conn.commit()
        return updated

    def get_recent_rejects(self, days: int = 7, limit: int = 500) -> List[JobPosting]:
        """Hard rejects evaluated within ``days``, newest first: rows with a stored reject cause, and rows from
        before causes were stored (no cause, no facts) flagged as a hard reject or scored at or below 2.0
        (``scoring.stored_reject_cause`` names their cause)."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE eval_status = 'evaluated'
                  AND datetime(evaluated_at) >= datetime('now', '-' || ? || ' days')
                  AND (eval_reject_cause IS NOT NULL
                       OR (eval_work_mode IS NULL AND (eval_hard_reject = 1 OR eval_score <= 2.0)))
                ORDER BY datetime(evaluated_at) DESC, id DESC LIMIT ?
                """,
                (days, limit),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def get_stats(self, pending_threshold: float = 6.0) -> Dict[str, int]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            total = cursor.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            prefiltered = cursor.execute("SELECT COUNT(*) FROM jobs WHERE pre_filtered = 1").fetchone()[0]
            evaluated = cursor.execute("SELECT COUNT(*) FROM jobs WHERE eval_status = 'evaluated'").fetchone()[0]
            failed = cursor.execute("SELECT COUNT(*) FROM jobs WHERE eval_status = 'failed'").fetchone()[0]
            instant = cursor.execute("SELECT COUNT(*) FROM jobs WHERE notification_status = 'instant_sent'").fetchone()[0]
            digest = cursor.execute("SELECT COUNT(*) FROM jobs WHERE notification_status = 'digest_sent'").fetchone()[0]
            pending_digest = cursor.execute("SELECT COUNT(*) FROM jobs WHERE eval_status = 'evaluated' AND notification_status = 'pending' AND eval_score >= ?", (pending_threshold,)).fetchone()[0]
            return {
                "total_jobs": total,
                "prefiltered_jobs": prefiltered,
                "evaluated_jobs": evaluated,
                "failed_jobs": failed,
                "instant_sent": instant,
                "digest_sent": digest,
                "pending_digest": pending_digest
            }

    # ----- run log and health state (the morning message and the health alerts) -----

    def record_cycle(self, record: CycleRecord, keep_days: int = CYCLE_LOG_KEEP_DAYS) -> None:
        """Store one daemon cycle and drop rows older than ``keep_days`` (one transaction)."""
        cutoff = utc_iso(datetime.now(timezone.utc) - timedelta(days=keep_days))
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT INTO cycle_log (
                    started_at, ended_at, skip_reason, calls_ok, calls_empty, calls_failed, boards,
                    new_jobs, prefiltered, evaluated, wow_sent, ai_state, error
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    utc_iso(record.started_at), utc_iso(record.ended_at), record.skip_reason,
                    record.calls_ok, record.calls_empty, record.calls_failed, boards_to_json(record.boards),
                    record.new_jobs, record.prefiltered, record.evaluated, record.wow_sent, record.ai_state,
                    record.error,
                ),
            )
            conn.execute("DELETE FROM cycle_log WHERE datetime(started_at) < datetime(?)", (cutoff,))

    def _read_cycles(self, where: str, params: tuple, order: str, limit: Optional[int] = None) -> List[CycleRecord]:
        sql = f"SELECT * FROM cycle_log WHERE {where} ORDER BY datetime(started_at) {order}, id {order}"
        if limit is not None:
            sql += f" LIMIT {int(limit)}"
        with self._get_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        records = (record_from_row(dict(r)) for r in rows)
        return [r for r in records if r is not None]

    def get_cycles_since(self, since: datetime) -> List[CycleRecord]:
        """Cycles that started at or after ``since``, oldest first."""
        return self._read_cycles("datetime(started_at) >= datetime(?)", (utc_iso(since),), "ASC")

    def get_last_cycle_before(self, moment: datetime) -> Optional[CycleRecord]:
        """The newest cycle that started before ``moment`` (None when there is none)."""
        rows = self._read_cycles("datetime(started_at) < datetime(?)", (utc_iso(moment),), "DESC", limit=1)
        return rows[0] if rows else None

    def get_health_value(self, key: str) -> Optional[str]:
        with self._get_connection() as conn:
            row = conn.execute("SELECT value FROM health_state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_health_value(self, key: str, value: str) -> None:
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO health_state (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def get_window_job_counts(self, since: datetime, threshold: float) -> WindowJobCounts:
        """The job counts of the morning message's window (see ``WindowJobCounts``)."""
        start = utc_iso(since)
        in_window = "datetime({col}) >= datetime(:since)"
        scored = f"eval_status = 'evaluated' AND {in_window.format(col='evaluated_at')}"
        with self._get_connection() as conn:
            row = conn.execute(
                f"""
                SELECT
                    SUM(CASE WHEN {in_window.format(col='created_at')} THEN 1 ELSE 0 END) AS new_jobs,
                    SUM(CASE WHEN {in_window.format(col='created_at')} AND pre_filtered = 1 THEN 1 ELSE 0 END)
                        AS dropped,
                    SUM(CASE WHEN {scored} THEN 1 ELSE 0 END) AS scored,
                    SUM(CASE WHEN {scored} AND eval_score >= :threshold THEN 1 ELSE 0 END) AS reached,
                    SUM(CASE WHEN {scored} AND eval_hard_reject = 1 THEN 1 ELSE 0 END) AS hard_rejects,
                    SUM(CASE WHEN {scored} AND eval_is_core_role = 0 THEN 1 ELSE 0 END) AS not_core,
                    SUM(CASE WHEN instant_sent_at IS NOT NULL AND {in_window.format(col='instant_sent_at')}
                             THEN 1 ELSE 0 END)
                    + SUM(CASE WHEN digest_sent_at IS NOT NULL AND {in_window.format(col='digest_sent_at')}
                             THEN 1 ELSE 0 END) AS already_sent,
                    SUM(CASE WHEN eval_status = 'unprocessed' AND pre_filtered = 0 THEN 1 ELSE 0 END) AS backlog
                FROM jobs
                """,
                {"since": start, "threshold": threshold},
            ).fetchone()
        values = {key: int(row[key] or 0) for key in row.keys()}
        return WindowJobCounts(**values)

    def get_drop_breakdown(self, since: datetime) -> List[Tuple[Optional[str], Optional[str], int]]:
        """``(rule_key, reason, count)`` of the postings pre-filtered in the window."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT pre_filter_rule, pre_filter_reason, COUNT(*) AS n FROM jobs
                WHERE pre_filtered = 1 AND datetime(created_at) >= datetime(?)
                GROUP BY pre_filter_rule, pre_filter_reason
                """,
                (utc_iso(since),),
            ).fetchall()
        return [(r["pre_filter_rule"], r["pre_filter_reason"], int(r["n"])) for r in rows]

    def get_closest_misses(self, since: datetime, limit: int = 3) -> List[JobPosting]:
        """The best-scored jobs of the window that were dismissed for scoring below the digest threshold."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE eval_status = 'evaluated' AND notification_status = 'dismissed'
                  AND datetime(evaluated_at) >= datetime(?)
                ORDER BY eval_score DESC, id ASC LIMIT ?
                """,
                (utc_iso(since), limit),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def get_scored_below(self, since: datetime, threshold: float, limit: int) -> List[JobPosting]:
        """Jobs evaluated in the window that scored below ``threshold``, best first (input of the AI summary)."""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM jobs
                WHERE eval_status = 'evaluated' AND eval_score < ? AND datetime(evaluated_at) >= datetime(?)
                ORDER BY eval_score DESC, id ASC LIMIT ?
                """,
                (threshold, utc_iso(since), limit),
            ).fetchall()
        return [self._row_to_job(r) for r in rows]

    def _row_to_job(self, row: sqlite3.Row) -> JobPosting:
        return JobPosting(
            id=row["id"],
            dedup_hash=row["dedup_hash"],
            site=row["site"],
            external_id=row["external_id"],
            job_url=row["job_url"],
            job_url_direct=row["job_url_direct"],
            title=row["title"],
            company=row["company"],
            location=row["location"],
            job_type=row["job_type"],
            date_posted=row["date_posted"],
            salary_min=row["salary_min"],
            salary_max=row["salary_max"],
            salary_currency=row["salary_currency"],
            salary_interval=row["salary_interval"],
            description=row["description"],
            is_remote=bool(row["is_remote"]),
            pre_filtered=bool(row["pre_filtered"]),
            pre_filter_reason=row["pre_filter_reason"],
            pre_filter_rule=row["pre_filter_rule"],
            eval_status=row["eval_status"],
            eval_score=row["eval_score"],
            eval_is_wow=bool(row["eval_is_wow"]),
            eval_summary_uk=row["eval_summary_uk"],
            eval_reasoning=row["eval_reasoning"],
            eval_languages=json.loads(row["eval_languages"]) if row["eval_languages"] else [],
            eval_pros=json.loads(row["eval_pros"]) if row["eval_pros"] else [],
            eval_cons=json.loads(row["eval_cons"]) if row["eval_cons"] else [],
            eval_error=row["eval_error"],
            evaluated_at=_parse_dt(row["evaluated_at"]),
            eval_model=row["eval_model"],
            eval_attempts=row["eval_attempts"] or 0,
            eval_raw_score=row["eval_raw_score"],
            eval_is_core_role=_opt_bool(row["eval_is_core_role"]),
            eval_bonus_flag=_opt_bool(row["eval_bonus_flag"]),
            eval_hard_reject=_opt_bool(row["eval_hard_reject"]),
            eval_work_mode=row["eval_work_mode"],
            eval_office_city=row["eval_office_city"],
            eval_required_languages=_json_list(row["eval_required_languages"]),
            eval_location_verdict=row["eval_location_verdict"],
            eval_location_reason=row["eval_location_reason"],
            eval_language_verdict=row["eval_language_verdict"],
            eval_language_checks=_json_list(row["eval_language_checks"]),
            eval_reject_cause=row["eval_reject_cause"],
            source_query=row["source_query"],
            remote_status=row["remote_status"] or "unverified",
            notification_status=row["notification_status"],
            instant_sent_at=_parse_dt(row["instant_sent_at"]),
            digest_sent_at=_parse_dt(row["digest_sent_at"]),
            created_at=_parse_dt(row["created_at"]),
            updated_at=_parse_dt(row["updated_at"]),
        )
