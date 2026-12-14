"""Problem detection, the alert tracker and gap detection over the run log (pure, no network)."""
from datetime import datetime, timedelta, timezone

from src.health.detect import (
    KEY_AI,
    KEY_NO_NEW,
    KEY_SEARCHES,
    ProblemTracker,
    detect_problems,
    find_gaps,
)
from src.health.records import (
    AI_DOWN,
    AI_IDLE,
    AI_NO_KEY,
    AI_OK,
    SKIP_DB_BUSY,
    SKIP_PAUSED,
    BoardCounts,
    CycleRecord,
)

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def _cycle(hours_ago: float, *, boards=None, new=0, skip=None, ai=AI_IDLE, minutes=10) -> CycleRecord:
    boards = boards or {"indeed": BoardCounts(ok=1)}
    start = NOW - timedelta(hours=hours_ago)
    ok = sum(c.ok for c in boards.values())
    empty = sum(c.empty for c in boards.values())
    failed = sum(c.failed for c in boards.values())
    return CycleRecord(
        started_at=start,
        ended_at=start + timedelta(minutes=minutes),
        skip_reason=skip,
        calls_ok=0 if skip else ok,
        calls_empty=0 if skip else empty,
        calls_failed=0 if skip else failed,
        boards=() if skip else tuple(boards.items()),
        new_jobs=new,
        ai_state=ai,
    )


FAILED = {"linkedin": BoardCounts(failed=2, reasons=(("blocked (429)", 2),)), "indeed": BoardCounts(failed=1)}
LI_FAILED_INDEED_OK = {
    "linkedin": BoardCounts(failed=2, reasons=(("blocked (429)", 2),)),
    "indeed": BoardCounts(ok=2),
}


# --- every search failed -----------------------------------------------------------------------------


def test_every_search_failed_twice_in_a_row_is_a_problem():
    detection = detect_problems([_cycle(12, new=3), _cycle(6, boards=FAILED), _cycle(0.2, boards=FAILED)], NOW, 0)
    assert KEY_SEARCHES in detection.active
    alert = detection.active[KEY_SEARCHES].alert
    assert "Every search failed in the last 2 runs" in alert
    assert "linkedin: blocked (429)" in alert


def test_one_failed_cycle_is_not_a_problem_and_paused_cycles_do_not_break_the_streak():
    assert KEY_SEARCHES not in detect_problems([_cycle(6, new=1), _cycle(0.2, boards=FAILED)], NOW, 0).active
    cycles = [_cycle(18, boards=FAILED), _cycle(12, skip=SKIP_PAUSED), _cycle(0.2, boards=FAILED)]
    assert KEY_SEARCHES in detect_problems(cycles, NOW, 0).active


def test_searches_are_undecided_while_the_latest_cycle_did_not_search():
    detection = detect_problems([_cycle(12, boards=FAILED), _cycle(6, boards=FAILED), _cycle(0.2, skip=SKIP_PAUSED)], NOW, 0)
    assert KEY_SEARCHES not in detection.active
    assert not detection.is_decided(KEY_SEARCHES)
    assert not detection.is_decided(KEY_NO_NEW)
    assert not detection.is_decided("board:linkedin")
    assert not detect_problems([], NOW, 0).is_decided(KEY_SEARCHES)


# --- no new jobs -------------------------------------------------------------------------------------


def test_no_new_jobs_for_24_hours_while_searching():
    cycles = [_cycle(h) for h in (24.1, 18, 12, 6, 0.2)]
    detection = detect_problems(cycles, NOW, 0)
    assert KEY_NO_NEW in detection.active
    assert "No new jobs for 24 h" in detection.active[KEY_NO_NEW].alert


def test_no_new_jobs_needs_a_full_day_and_breaks_on_a_pause_or_a_new_job():
    assert KEY_NO_NEW not in detect_problems([_cycle(h) for h in (18, 12, 6, 0.2)], NOW, 0).active
    with_pause = [_cycle(30), _cycle(24.1, skip=SKIP_PAUSED), _cycle(12), _cycle(0.2)]
    assert KEY_NO_NEW not in detect_problems(with_pause, NOW, 0).active
    with_new = [_cycle(30), _cycle(24.1, new=2), _cycle(12), _cycle(0.2)]
    assert KEY_NO_NEW not in detect_problems(with_new, NOW, 0).active
    busy_in_between = [_cycle(24.1), _cycle(12, skip=SKIP_DB_BUSY), _cycle(0.2)]
    assert KEY_NO_NEW in detect_problems(busy_in_between, NOW, 0).active


def test_every_search_failing_hides_the_no_new_and_board_problems():
    cycles = [_cycle(h, boards=FAILED) for h in (30, 24.1, 18, 12, 6, 0.2)]
    detection = detect_problems(cycles, NOW, 0)
    assert set(detection.active) == {KEY_SEARCHES}
    assert not detection.is_decided(KEY_NO_NEW)
    assert not detection.is_decided("board:linkedin")


# --- one board ---------------------------------------------------------------------------------------


def test_one_board_failing_every_call_for_a_day():
    cycles = [_cycle(h, boards=LI_FAILED_INDEED_OK, new=1) for h in (24.1, 18, 12, 6, 0.2)]
    detection = detect_problems(cycles, NOW, 0)
    assert set(detection.active) == {"board:linkedin"}
    alert = detection.active["board:linkedin"].alert
    assert "linkedin: every search failed for 24 h" in alert and "blocked (429)" in alert
    assert detection.active["board:linkedin"].recovery == "✅ linkedin works again."
    assert detection.is_decided("board:indeed")
    assert not detection.is_decided("board:glassdoor")  # not called in the latest cycle


def test_one_board_failing_for_less_than_a_day_or_recovering():
    assert not detect_problems([_cycle(h, boards=LI_FAILED_INDEED_OK, new=1) for h in (18, 6)], NOW, 0).active
    fixed = [_cycle(24.1, boards=LI_FAILED_INDEED_OK, new=1), _cycle(0.2, boards={"linkedin": BoardCounts(ok=1)}, new=1)]
    detection = detect_problems(fixed, NOW, 0)
    assert not detection.active and detection.is_decided("board:linkedin")


# --- AI providers ------------------------------------------------------------------------------------


def test_ai_down_twice_in_a_row_ignoring_idle_cycles():
    cycles = [_cycle(18, ai=AI_OK, new=1), _cycle(12, ai=AI_DOWN, new=1), _cycle(6, ai=AI_IDLE, new=1),
              _cycle(0.2, ai=AI_DOWN, new=1)]
    detection = detect_problems(cycles, NOW, 17)
    assert KEY_AI in detection.active
    assert "No AI provider answered in the last 2 runs" in detection.active[KEY_AI].alert
    assert "17 jobs are waiting to be scored" in detection.active[KEY_AI].alert


def test_ai_no_key_has_its_own_text_and_idle_cycles_decide_nothing():
    detection = detect_problems([_cycle(6, ai=AI_NO_KEY, new=1), _cycle(0.2, ai=AI_NO_KEY, new=1)], NOW, 3)
    assert "No LLM key is configured" in detection.active[KEY_AI].alert
    assert not detect_problems([_cycle(6, new=1), _cycle(0.2, new=1)], NOW, 0).is_decided(KEY_AI)
    recovered = detect_problems([_cycle(6, ai=AI_DOWN, new=1), _cycle(0.2, ai=AI_OK, new=1)], NOW, 0)
    assert not recovered.active and recovered.is_decided(KEY_AI)


# --- tracker -----------------------------------------------------------------------------------------


def test_tracker_alerts_once_and_recovers_only_decided_keys():
    tracker = ProblemTracker()
    failing = detect_problems([_cycle(6, boards=FAILED), _cycle(0.2, boards=FAILED)], NOW, 0)
    new, recovered = tracker.changes(failing)
    assert [p.key for p in new] == [KEY_SEARCHES] and recovered == []
    tracker.mark_alerted(new[0])
    assert tracker.changes(failing) == ([], [])

    paused = detect_problems([_cycle(6, boards=FAILED), _cycle(0.2, skip=SKIP_PAUSED)], NOW, 0)
    assert tracker.changes(paused) == ([], [])  # undecided: neither a new alert nor a recovery

    working = detect_problems([_cycle(6, boards=FAILED), _cycle(0.2, new=1)], NOW, 0)
    new, recovered = tracker.changes(working)
    assert new == [] and [p.recovery for p in recovered] == ["✅ Searches work again."]
    tracker.mark_recovered(KEY_SEARCHES)
    assert tracker.changes(working) == ([], [])


# --- gaps --------------------------------------------------------------------------------------------


def test_gap_between_cycles_longer_than_twice_the_interval():
    since = NOW - timedelta(hours=24)
    cycles = [_cycle(70), _cycle(20), _cycle(14), _cycle(8), _cycle(2)]  # 70 h -> 20 h: the bot was down
    gaps = find_gaps(cycles, since, NOW, interval_hours=6)
    assert gaps == [(cycles[0].ended_at, cycles[1].started_at)]


def test_no_gap_inside_the_tolerance_and_old_gaps_are_left_out():
    since = NOW - timedelta(hours=24)
    assert find_gaps([_cycle(h) for h in (23, 13, 2)], since, NOW, interval_hours=6) == []  # 10 h < 12 h
    old = [_cycle(100)] + [_cycle(h) for h in range(60, 0, -6)]  # the 100 -> 60 gap ended before the window
    assert find_gaps(old, since, NOW, interval_hours=6) == []
    assert find_gaps([], since, NOW, interval_hours=6) == []


def test_trailing_gap_means_no_run_has_finished_since():
    since = NOW - timedelta(hours=24)
    cycles = [_cycle(30), _cycle(20)]
    assert find_gaps(cycles, since, NOW, interval_hours=6) == [(cycles[1].ended_at, None)]
