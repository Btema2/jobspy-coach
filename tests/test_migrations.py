import sqlite3
import threading
from pathlib import Path

from src.profile import legacy_seed
from src.storage import migrations
from src.storage.db import Database
from src.storage.migrations import apply_migrations
from tests.test_storage import _OLD_SCHEMA

LATEST = migrations.MIGRATIONS[-1][0]

_JOBS_NEW = {
    "source_query", "remote_status", "eval_raw_score",
    "eval_is_core_role", "eval_bonus_flag", "eval_hard_reject",
}
_RUNS_NEW = {"rows_returned", "prefiltered", "outcome", "query_key"}


def _cols(db_file: Path, table: str) -> set:
    conn = sqlite3.connect(db_file)
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    finally:
        conn.close()


def _scalar(db_file: Path, sql: str):
    conn = sqlite3.connect(db_file)
    try:
        return conn.execute(sql).fetchone()[0]
    finally:
        conn.close()


def test_fresh_db_has_foundations_schema(tmp_path: Path):
    db_file = tmp_path / "fresh.db"
    Database(db_file).init_db()

    assert _JOBS_NEW <= _cols(db_file, "jobs")
    assert _RUNS_NEW <= _cols(db_file, "scrape_runs")
    assert {"job_id", "query_key", "first_seen", "last_seen"} <= _cols(db_file, "job_hits")
    assert _scalar(db_file, "SELECT MAX(version) FROM schema_version") == LATEST
    assert _scalar(
        db_file,
        "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND tbl_name='job_hits' "
        "AND sql LIKE '%query_key%'",
    ) >= 1


def test_old_schema_db_keeps_rows_and_gains_schema(tmp_path: Path):
    db_file = tmp_path / "old.db"
    conn = sqlite3.connect(db_file)
    conn.executescript(_OLD_SCHEMA)
    conn.execute(
        "INSERT INTO jobs (dedup_hash, site, job_url, title, company, location, description) "
        "VALUES ('h1', 'indeed', 'u', 't', 'c', 'l', 'd')"
    )
    conn.commit()
    conn.close()

    db = Database(db_file)
    db.init_db()
    db.init_db()

    job = db.get_job_by_hash("h1")
    assert job is not None and job.title == "t"
    assert _JOBS_NEW <= _cols(db_file, "jobs")
    assert _RUNS_NEW <= _cols(db_file, "scrape_runs")
    assert _scalar(db_file, "SELECT COUNT(*) FROM schema_version") == LATEST
    assert _scalar(db_file, "SELECT remote_status FROM jobs WHERE dedup_hash='h1'") == "unverified"


def test_init_db_is_safe_when_run_concurrently(tmp_path: Path):
    db_file = tmp_path / "race.db"
    barrier = threading.Barrier(2)
    errors = []

    def run():
        try:
            barrier.wait(timeout=5)
            Database(db_file).init_db()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    assert _scalar(db_file, "SELECT COUNT(*) FROM schema_version") == LATEST


def test_existing_ensure_column_import_still_works():
    from src.storage.db import _ensure_column

    assert callable(_ensure_column)


def test_profile_tables_created(tmp_path: Path):
    db_file = tmp_path / "profile.db"
    Database(db_file).init_db()

    conn = sqlite3.connect(db_file)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {
        "profile", "roles", "role_terms", "markets", "pinned_queries", "rules", "profile_versions",
    } <= tables
    assert _scalar(db_file, "SELECT MAX(version) FROM schema_version") == LATEST


def _tables(db_file: Path) -> set:
    conn = sqlite3.connect(db_file)
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


def test_applying_only_migrations_1_to_4_leaves_the_llm_tables_absent(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "nobot.db"
    monkeypatch.setattr(migrations, "MIGRATIONS", [m for m in migrations.MIGRATIONS if m[0] <= 4])
    Database(db_file).init_db()

    tables = _tables(db_file)
    assert "bot_state" in tables
    assert not ({"pending_change", "conversation", "llm_consent"} & tables)
    assert _scalar(db_file, "SELECT MAX(version) FROM schema_version") == 4


def test_migration_5_creates_llm_tables_idempotent(tmp_path: Path):
    db_file = tmp_path / "m5.db"
    Database(db_file).init_db()

    assert _scalar(db_file, "SELECT name FROM schema_version WHERE version = 5") == "llm_layer"
    assert {"pending_change", "conversation", "llm_consent"} <= _tables(db_file)
    assert _cols(db_file, "pending_change") == {
        "chat_id", "change_id", "base_version", "mode", "operations", "message_id", "created_at",
    }
    assert _cols(db_file, "conversation") == {"chat_id", "state", "context", "updated_at"}
    assert _cols(db_file, "llm_consent") == {"chat_id", "notice_version", "acknowledged_at"}
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("INSERT INTO conversation (chat_id, updated_at) VALUES (1, 0)")
        assert apply_migrations(conn) == LATEST
        conn.execute("DELETE FROM schema_version WHERE version = 5")
        assert apply_migrations(conn) == LATEST
        conn.commit()
        # the second run neither drops nor duplicates
        assert conn.execute("SELECT state FROM conversation WHERE chat_id = 1").fetchone()[0] == "idle"
    finally:
        conn.close()


def test_migration_4_creates_bot_state_single_row(tmp_path: Path):
    db_file = tmp_path / "m4.db"
    Database(db_file).init_db()

    assert _scalar(db_file, "SELECT name FROM schema_version WHERE version = 4") == "bot_core"
    conn = sqlite3.connect(db_file)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM bot_state").fetchone()
        assert row["id"] == 1 and row["update_offset"] == 0 and row["pairing_attempts"] == 0
        assert row["paired_user_id"] is None and row["paired_chat_id"] is None
        assert row["pairing_code_hash"] is None and row["pairing_expires_at"] is None
        assert row["wizard_state"] is None
        assert apply_migrations(conn) == LATEST
        conn.execute("DELETE FROM schema_version WHERE version = 4")
        assert apply_migrations(conn) == LATEST
        conn.commit()
    finally:
        conn.close()
    assert _scalar(db_file, "SELECT COUNT(*) FROM bot_state") == 1


def test_migration_3_adds_pre_filter_rule_column(tmp_path: Path):
    db_file = tmp_path / "m3.db"
    Database(db_file).init_db()

    assert "pre_filter_rule" in _cols(db_file, "jobs")
    assert _scalar(
        db_file,
        "SELECT COUNT(*) FROM sqlite_master WHERE type='index' AND name='idx_jobs_prefiltered'",
    ) == 1
    assert _scalar(db_file, "SELECT name FROM schema_version WHERE version = 3") == "rules_and_rubric"


def _insert_profile(conn, core, adjacent, dealbreakers):
    conn.execute(
        "INSERT INTO profile (id, version, core_role_definition, adjacent_role_definition, dealbreakers, "
        "updated_at) VALUES (1, 4, ?, ?, ?, 'now')",
        (core, adjacent, dealbreakers),
    )


def test_migration_3_rewrites_only_unedited_seed_text(tmp_path: Path):
    db_file = tmp_path / "m3seed.db"
    Database(db_file).init_db()
    conn = sqlite3.connect(db_file)
    edited = legacy_seed.LEGACY_V1_ADJACENT_ROLE_DEFINITION + " My own edit."
    _insert_profile(conn, legacy_seed.LEGACY_V1_CORE_ROLE_DEFINITION, edited, legacy_seed.LEGACY_V1_DEALBREAKERS)
    conn.execute("DELETE FROM schema_version WHERE version = 3")
    conn.commit()

    assert apply_migrations(conn) == LATEST
    conn.commit()
    row = conn.execute(
        "SELECT version, core_role_definition, adjacent_role_definition, dealbreakers FROM profile"
    ).fetchone()
    assert row == (
        4, legacy_seed.LEGACY_CORE_ROLE_DEFINITION, edited, legacy_seed.LEGACY_DEALBREAKERS,
    )

    conn.execute("DELETE FROM schema_version WHERE version = 3")
    conn.commit()
    before = conn.total_changes
    apply_migrations(conn)
    # The second run rewrites nothing: the new bodies no longer equal the V1 texts.
    assert conn.total_changes - before == 1  # only the schema_version row
    assert conn.execute("SELECT core_role_definition FROM profile").fetchone()[0] == (
        legacy_seed.LEGACY_CORE_ROLE_DEFINITION
    )
    conn.close()


def test_migration_3_rewrites_the_first_branch_3_wording_too(tmp_path: Path):
    db_file = tmp_path / "m3v2.db"
    Database(db_file).init_db()
    conn = sqlite3.connect(db_file)
    edited = legacy_seed.LEGACY_V2_CORE_ROLE_DEFINITION + " My own edit."
    _insert_profile(
        conn, edited, legacy_seed.LEGACY_V2_ADJACENT_ROLE_DEFINITION, legacy_seed.LEGACY_DEALBREAKERS
    )
    conn.execute("DELETE FROM schema_version WHERE version = 3")
    conn.commit()

    apply_migrations(conn)
    conn.commit()

    row = conn.execute("SELECT core_role_definition, adjacent_role_definition, dealbreakers FROM profile").fetchone()
    assert row == (edited, legacy_seed.LEGACY_ADJACENT_ROLE_DEFINITION, legacy_seed.LEGACY_DEALBREAKERS)
    conn.execute("DELETE FROM schema_version WHERE version = 3")
    conn.commit()
    before = conn.total_changes
    apply_migrations(conn)
    assert conn.total_changes - before == 1  # idempotent: only the schema_version row
    conn.close()


def test_migration_6_adds_bot_members_and_owner_name_idempotent(tmp_path: Path):
    db_file = tmp_path / "m6.db"
    Database(db_file).init_db()

    assert _scalar(db_file, "SELECT name FROM schema_version WHERE version = 6") == "bot_members"
    assert _cols(db_file, "bot_members") == {"user_id", "chat_id", "name", "added_at"}
    assert "paired_name" in _cols(db_file, "bot_state")
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("INSERT INTO bot_members (user_id, chat_id, name, added_at) VALUES (5, 5, 'x', 't')")
        conn.execute("DELETE FROM schema_version WHERE version = 6")
        assert apply_migrations(conn) == LATEST
        conn.commit()
        # the second run neither drops nor duplicates
        assert conn.execute("SELECT COUNT(*) FROM bot_members").fetchone()[0] == 1
    finally:
        conn.close()


def test_migration_7_adds_the_run_log_and_health_state_idempotent(tmp_path: Path):
    db_file = tmp_path / "m7.db"
    Database(db_file).init_db()

    assert _scalar(db_file, "SELECT name FROM schema_version WHERE version = 7") == "health_log"
    assert _cols(db_file, "cycle_log") == {
        "id", "started_at", "ended_at", "skip_reason", "calls_ok", "calls_empty", "calls_failed",
        "boards", "new_jobs", "prefiltered", "evaluated", "wow_sent", "ai_state", "error",
    }
    assert _cols(db_file, "health_state") == {"key", "value"}
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            "INSERT INTO cycle_log (started_at, ended_at, ai_state) VALUES ('2026-01-01T00:00:00+00:00', "
            "'2026-01-01T00:10:00+00:00', 'idle')"
        )
        conn.execute("INSERT INTO health_state (key, value) VALUES ('last_morning_at', 'x')")
        conn.execute("DELETE FROM schema_version WHERE version = 7")
        assert apply_migrations(conn) == LATEST
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM cycle_log").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM health_state").fetchone()[0] == 1
    finally:
        conn.close()


_PROFILE_NEW = {"candidate_languages", "work_locations"}
_JOBS_FIT = {
    "eval_work_mode", "eval_office_city", "eval_required_languages", "eval_location_verdict",
    "eval_location_reason", "eval_language_verdict", "eval_language_checks", "eval_reject_cause",
}


def _build_v7_db(db_file: Path, monkeypatch) -> None:
    """A database migrated to version 7 only, with a stored profile row and one evaluated job."""
    monkeypatch.setattr(migrations, "MIGRATIONS", [m for m in migrations.MIGRATIONS if m[0] <= 7])
    Database(db_file).init_db()
    monkeypatch.undo()
    conn = sqlite3.connect(db_file)
    try:
        conn.execute(
            "INSERT INTO profile (id, version, persona, wow_threshold, digest_threshold, paused, updated_at) "
            "VALUES (1, 3, '<PERSONA>', 9.0, 7.0, 1, 'now')"
        )
        conn.execute(
            "INSERT INTO jobs (dedup_hash, site, job_url, title, company, location, description, eval_status, "
            "eval_score, eval_hard_reject) VALUES ('h8', 'linkedin', 'u', '<TITLE>', '<CO>', "
            "'Lisbon, Lisbon, Portugal', 'd', 'dismissed', 2.0, 1)"
        )
        conn.commit()
    finally:
        conn.close()


def test_migration_8_structured_fit_on_an_existing_database(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "m8.db"
    _build_v7_db(db_file, monkeypatch)
    assert not (_PROFILE_NEW & _cols(db_file, "profile"))
    assert not (_JOBS_FIT & _cols(db_file, "jobs"))

    Database(db_file).init_db()

    assert LATEST >= 8
    assert _scalar(db_file, "SELECT name FROM schema_version WHERE version = 8") == "structured_fit"
    assert _PROFILE_NEW <= _cols(db_file, "profile")
    assert _JOBS_FIT <= _cols(db_file, "jobs")
    conn = sqlite3.connect(db_file)
    try:
        conn.row_factory = sqlite3.Row
        profile = conn.execute("SELECT * FROM profile").fetchone()
        assert profile["candidate_languages"] == "[]" and profile["work_locations"] == "{}"
        assert profile["version"] == 3 and profile["persona"] == "<PERSONA>"
        job = conn.execute("SELECT * FROM jobs WHERE dedup_hash = 'h8'").fetchone()
        assert job["title"] == "<TITLE>" and job["eval_status"] == "dismissed" and job["eval_score"] == 2.0
        assert all(job[c] is None for c in _JOBS_FIT)
    finally:
        conn.close()

    from src.profile.snapshot import WorkLocations
    from src.profile.store import ProfileStore

    snap = ProfileStore(Database(db_file)).read_snapshot()
    assert snap is not None and snap.version == 3 and snap.fields.persona == "<PERSONA>"
    assert snap.fields.wow_threshold == 9.0 and snap.fields.paused is True
    assert snap.fields.candidate_languages == () and snap.fields.work_locations == WorkLocations()


def test_migration_8_second_run_changes_nothing(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "m8twice.db"
    _build_v7_db(db_file, monkeypatch)
    Database(db_file).init_db()
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("DELETE FROM schema_version WHERE version = 8")
        conn.commit()
        before = conn.total_changes
        assert apply_migrations(conn) == LATEST
        conn.commit()
        assert conn.total_changes - before == 1  # only the schema_version row
        assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    finally:
        conn.close()


def test_fresh_database_has_the_structured_fit_columns(tmp_path: Path):
    db_file = tmp_path / "fresh8.db"
    Database(db_file).init_db()

    assert _PROFILE_NEW <= _cols(db_file, "profile")
    assert _JOBS_FIT <= _cols(db_file, "jobs")
