"""Formatting of the quiet-day report and the digest's health line (no network)."""
from datetime import datetime, timedelta, timezone

from src.health.report import format_health_line, format_quiet_report
from src.health.window import DROP_OTHER, DROP_SHORT, DROP_TERM, DropReason, WindowStats
from src.storage.db import WindowJobCounts
from src.storage.models import JobPosting

NOW = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
TZ = "UTC"


def _counts(**kw) -> WindowJobCounts:
    base = dict(new_jobs=52, dropped=31, scored=21, reached=0, hard_rejects=6, not_core=9, already_sent=0, backlog=0)
    base.update(kw)
    return WindowJobCounts(**base)


def _miss(n: int, score: float, **kw) -> JobPosting:
    base = dict(
        dedup_hash=f"m{n}", site="indeed", job_url=f"https://example.test/{n}?a=1&b=2", title=f"Lead <{n}>",
        company="Acme & Co", location="Berlin", description="d", eval_score=score,
        eval_cons=["Requires German C1"], eval_reasoning="Good overlap but language gap.",
    )
    base.update(kw)
    return JobPosting(**base)


def _stats(**kw) -> WindowStats:
    base = dict(
        since=NOW - timedelta(hours=24), now=NOW, first=False, runs=4, searches_ok=35, searches_empty=0,
        searches_failed=3, problems=(("linkedin", "blocked (429)", 3),), gaps=(), counts=_counts(),
        drops=(DropReason(DROP_TERM, "junior", 18), DropReason(DROP_SHORT, "", 7), DropReason(DROP_OTHER, "x <y>", 2)),
        misses=(_miss(1, 6.2), _miss(2, 5.8, eval_cons=[], eval_reasoning="Mostly admin work.")), paused=False,
    )
    base.update(kw)
    return WindowStats(**base)


def _report(stats=None, **kw) -> str:
    args = dict(date_str="14.12.2026", threshold=6.5, core_cap_on=True, summary=None, tip=("tip_rules", {}),
                lang="en", tz=TZ)
    args.update(kw)
    chunks = format_quiet_report(stats or _stats(), **args)
    assert len(chunks) == 1
    return chunks[0]


def test_quiet_report_layout_in_english():
    text = _report(summary="Most jobs required German <C1>.")
    assert text.startswith("🌙 <b>Quiet day | 14.12.2026</b>\nNothing reached 6.5 since 13.12 08:00.")
    assert "🔎 <b>Searches:</b> 38 (35 with results, 0 empty, 3 failed)" in text
    assert "   ⚠️ linkedin: blocked (429) ×3" in text
    assert "🆕 <b>New jobs:</b> 52" in text
    assert "🚫 <b>Dropped before scoring:</b> 31 (“junior” 18, short description 7, x &lt;y&gt; 2)" in text
    assert "🤖 <b>Scored by AI:</b> 21 (hard rejects: 6, not a core role: 9)" in text
    assert "1. ⭐️ <b>6.2</b> — <b>Lead &lt;1&gt;</b>" in text
    assert "🏢 Acme &amp; Co | 📍 Berlin" in text
    assert "➖ Requires German C1" in text and "➖ Mostly admin work." in text
    assert 'href="https://example.test/1?a=1&amp;b=2"' in text
    assert "💬 <b>Why most jobs missed:</b> Most jobs required German &lt;C1&gt;." in text
    assert text.endswith("💡 <b>Tip:</b> Most new jobs were dropped by the title rules before scoring. Check that "
                         "the rules are not too strict: /exclusions, and /dropped for the dropped titles.")


def test_quiet_report_variants():
    text = _report(_stats(first=True, counts=_counts(already_sent=2, backlog=12)), core_cap_on=False,
                   tip=("tip_close", {"threshold": "6.5"}))
    assert text.startswith("🌙 <b>No new jobs for the digest | 14.12.2026</b>\nAlready sent in the last 24 h: 2")
    assert "not a core role" not in text
    assert "⏳ <b>Waiting to be scored:</b> 12" in text
    assert "Why most jobs missed" not in text
    assert "/threshold can lower it" in text

    quiet = _report(_stats(searches_ok=0, searches_failed=0, problems=(), counts=_counts(dropped=0, scored=0, hard_rejects=0,
                    not_core=0), misses=(), paused=True), tip=("tip_paused", {}))
    assert "🔎 <b>Searches:</b> none ran" in quiet
    assert "Dropped before scoring" not in quiet
    assert "🤖 <b>Scored by AI:</b> 0\n" in quiet
    assert "No job was scored in this period." in quiet
    assert "⏸ Searching is paused; send /resume to start it again." in quiet


def test_gap_and_stuck_lines():
    gaps = ((NOW - timedelta(hours=70), NOW - timedelta(hours=20)), (NOW - timedelta(hours=14), None))
    text = _report(_stats(gaps=gaps))
    assert "⚠️ No searches ran from 11.12 10:00 to 13.12 12:00 (the bot was not running)." in text
    assert "⚠️ No run has finished since 13.12 18:00; a run may be stuck." in text


def test_quiet_report_in_ukrainian_and_the_legacy_default():
    for lang in ("uk", None):
        text = _report(lang=lang, summary="Причина.")
        assert text.startswith("🌙 <b>Тихий день | 14.12.2026</b>")
        assert "💬 <b>Чому більшість вакансій не пройшла:</b> Причина." in text
        assert "💡 <b>Порада:</b>" in text


def test_long_reports_are_chunked():
    misses = tuple(_miss(n, 5.0, title="T" * 120, eval_cons=["C" * 300]) for n in range(30))
    chunks = format_quiet_report(_stats(misses=misses), date_str="d", threshold=6.5, core_cap_on=True, summary=None,
                                 tip=("tip_scores", {}), lang="en", tz=TZ)
    assert len(chunks) > 1 and all(len(c) <= 3800 for c in chunks)


def test_health_line():
    line = format_health_line(_stats(), lang="en", tz=TZ)
    assert line == (
        "\n\n📊 <b>Since 13.12 08:00:</b> 38 searches (3 failed) · 52 new · 31 dropped before scoring · 21 scored"
        "\n   ⚠️ linkedin: blocked (429) ×3"
    )
    first = format_health_line(_stats(first=True, problems=(), paused=True), lang="uk", tz=TZ)
    assert first.startswith("\n\n📊 <b>Останні 24 год:</b> пошуків 38")
    assert first.endswith("⏸ Пошук призупинено; надішліть /resume, щоб відновити.")
