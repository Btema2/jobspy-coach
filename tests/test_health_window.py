"""Window statistics and the tip of the quiet report (no network)."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from src.health.records import BoardCounts, CycleRecord
from src.health.window import (
    DROP_EMPTY_TITLE,
    DROP_OTHER,
    DROP_SHORT,
    DROP_TERM,
    DropReason,
    WindowStats,
    choose_tip,
    collect_window,
    group_drops,
    window_start,
)
from src.storage.db import Database, WindowJobCounts
from src.storage.models import JobPosting

NOW = datetime.now(timezone.utc).replace(microsecond=0)


def _counts(**kw) -> WindowJobCounts:
    base = dict(new_jobs=20, dropped=2, scored=10, reached=0, hard_rejects=1, not_core=1, already_sent=0, backlog=0)
    base.update(kw)
    return WindowJobCounts(**base)


def _miss(score: float) -> JobPosting:
    return JobPosting(dedup_hash="m", site="indeed", job_url="u", title="t", company="c", location="l",
                      description="d", eval_score=score)


def _stats(**kw) -> WindowStats:
    base = dict(
        since=NOW - timedelta(hours=24), now=NOW, first=False, runs=4, searches_ok=10, searches_empty=2,
        searches_failed=1, problems=(), gaps=(), counts=_counts(), drops=(), misses=(_miss(4.0),), paused=False,
    )
    base.update(kw)
    return WindowStats(**base)


def test_window_start():
    assert window_start(None, NOW) == (NOW - timedelta(hours=24), True)
    assert window_start(NOW - timedelta(hours=30), NOW) == (NOW - timedelta(hours=30), False)
    assert window_start(NOW - timedelta(days=12), NOW) == (NOW - timedelta(days=7), False)
    assert window_start(NOW + timedelta(hours=1), NOW) == (NOW - timedelta(hours=24), True)  # clock moved back


def test_group_drops_labels_and_ranks():
    rows = [
        ("block:exact:junior", "x", 5), ("seniority:prefix:intern", "y", 2), (None, "DESCRIPTION_TOO_SHORT: a", 3),
        (None, "DESCRIPTION_TOO_SHORT: b", 4), (None, "TITLE_EMPTY", 1), ("seed:soft:EXCLUDED_TITLE_TRAP", "z", 6),
    ]
    assert group_drops(rows) == (
        DropReason(DROP_SHORT, "", 7),
        DropReason(DROP_OTHER, "excluded title trap", 6),
        DropReason(DROP_TERM, "junior", 5),
    )
    assert group_drops([(None, "TITLE_EMPTY", 1)]) == (DropReason(DROP_EMPTY_TITLE, "", 1),)


@pytest.mark.parametrize(
    "changes, key",
    [
        (dict(paused=True), "tip_paused"),
        (dict(searches_ok=0, searches_empty=0, searches_failed=0), "tip_no_searches"),
        (dict(searches_ok=0, searches_empty=0, searches_failed=5), "tip_all_failed"),
        (dict(counts=_counts(new_jobs=0, dropped=0)), "tip_no_new"),
        (dict(counts=_counts(new_jobs=20, dropped=10)), "tip_rules"),
        (dict(counts=_counts(scored=0)), "tip_unscored"),
        (dict(counts=_counts(scored=10, not_core=5)), "tip_core"),
        (dict(counts=_counts(scored=10, hard_rejects=6)), "tip_dealbreakers"),
        (dict(misses=(_miss(5.6),)), "tip_close"),
        (dict(), "tip_scores"),
        (dict(misses=()), "tip_scores"),
    ],
)
def test_choose_tip(changes, key):
    assert choose_tip(_stats(**changes), 6.5, core_cap_on=True)[0] == key


def test_core_tip_only_with_the_cap_on_and_close_tip_names_the_threshold():
    stats = _stats(counts=_counts(scored=10, not_core=8))
    assert choose_tip(stats, 6.5, core_cap_on=False)[0] == "tip_scores"
    assert choose_tip(_stats(misses=(_miss(6.0),)), 6.5, True) == ("tip_close", {"threshold": "6.5"})


def test_collect_window_from_the_database(tmp_path):
    db = Database(tmp_path / "w.db")
    db.init_db()
    since = NOW - timedelta(hours=24)

    def rec(hours_ago, **kw):
        start = NOW - timedelta(hours=hours_ago)
        return CycleRecord(started_at=start, ended_at=start + timedelta(minutes=5), **kw)

    li = BoardCounts(0, 0, 2, (("blocked (429)", 2),))
    db.record_cycle(rec(60, calls_ok=1))  # the cycle before the window: the bot then stopped for two days
    db.record_cycle(rec(10, calls_ok=3, calls_failed=2, boards=(("linkedin", li), ("indeed", BoardCounts(3)))))
    db.record_cycle(rec(4, calls_empty=1, calls_failed=2, boards=(("linkedin", li),)))

    stats = collect_window(db, since=since, now=NOW, first=False, threshold=6.5, interval_hours=6, paused=False)
    assert (stats.runs, stats.searches_ok, stats.searches_empty, stats.searches_failed) == (2, 3, 1, 4)
    assert stats.problems == (("linkedin", "blocked (429)", 4),)
    assert len(stats.gaps) == 1 and stats.gaps[0][1] == NOW - timedelta(hours=10)
    assert stats.counts.new_jobs == 0 and stats.misses == () and stats.drops == ()
    assert replace(stats, paused=True).paused
