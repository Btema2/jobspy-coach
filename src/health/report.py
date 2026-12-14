"""The morning health report of a quiet day and the health line under a normal digest (Telegram HTML).

Strings come from ``src/i18n.py`` (the profile's output language, like the digest). Every value from the
database or the AI summary is HTML-escaped here; the report is chunked at 3,800 UTF-16 units.
"""
import html
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from src.bot.render import chunk_html
from src.health.window import (
    DROP_EMPTY_TITLE,
    DROP_SHORT,
    DROP_TERM,
    WindowStats,
    fmt_threshold,
)
from src.i18n import t

MISS_REASON_CHARS = 200
SUMMARY_CHARS = 600


def _esc(value: object) -> str:
    return html.escape(str(value), quote=False)


def _clip(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def fmt_time(moment: datetime, tz: str) -> str:
    return moment.astimezone(ZoneInfo(tz)).strftime("%d.%m %H:%M")


def _period(stats: WindowStats, lang: Optional[str], tz: str) -> str:
    if stats.first:
        return t("period_day", lang)
    return t("period_since", lang, since=fmt_time(stats.since, tz))


def _status_lines(stats: WindowStats, lang: Optional[str], tz: str) -> List[str]:
    """Downtime, a stuck run and a pause: the lines that say the bot itself was not searching."""
    lines = []
    for start, end in stats.gaps:
        if end is None:
            lines.append(t("stuck_line", lang, start=fmt_time(start, tz)))
        else:
            lines.append(t("gap_line", lang, start=fmt_time(start, tz), end=fmt_time(end, tz)))
    if stats.paused:
        lines.append(t("paused_line", lang))
    return lines


def _problem_lines(stats: WindowStats, lang: Optional[str]) -> List[str]:
    return [
        t("problem_line", lang, board=_esc(board), reason=_esc(reason), count=str(count))
        for board, reason, count in stats.problems
    ]


def _drop_detail(stats: WindowStats, lang: Optional[str]) -> str:
    parts = []
    for drop in stats.drops:
        if drop.kind == DROP_SHORT:
            label = t("drop_short", lang)
        elif drop.kind == DROP_EMPTY_TITLE:
            label = t("drop_empty_title", lang)
        elif drop.kind == DROP_TERM:
            label = f"“{_esc(_clip(drop.text, 40))}”"
        else:
            label = _esc(_clip(drop.text, 40))
        parts.append(f"{label} {drop.count}")
    return f" ({', '.join(parts)})" if parts else ""


def _scored_detail(stats: WindowStats, lang: Optional[str], core_cap_on: bool) -> str:
    counts = stats.counts
    parts = []
    if counts.hard_rejects:
        parts.append(t("scored_hard", lang, count=str(counts.hard_rejects)))
    if core_cap_on and counts.not_core:
        parts.append(t("scored_not_core", lang, count=str(counts.not_core)))
    return f" ({', '.join(parts)})" if parts else ""


def _miss_reason(cons: List[str], reasoning: Optional[str]) -> str:
    first = next((c for c in cons if isinstance(c, str) and c.strip()), None)
    return _esc(_clip(first or reasoning or "—", MISS_REASON_CHARS))


def _miss_lines(stats: WindowStats, lang: Optional[str]) -> List[str]:
    if not stats.misses:
        return [t("no_misses", lang)]
    lines = [t("misses_header", lang)]
    for idx, job in enumerate(stats.misses, start=1):
        lines.append(
            t(
                "miss_item",
                lang,
                idx=str(idx),
                score=f"{job.eval_score:.1f}" if job.eval_score is not None else "-",
                title=_esc(_clip(job.title or "", 120)),
                company=_esc(_clip(job.company or "", 80)),
                location=_esc(_clip(job.location or "", 80)),
                reason=_miss_reason(job.eval_cons or [], job.eval_reasoning),
                url=html.escape(job.job_url or "", quote=True),
            )
        )
    return lines


def format_quiet_report(
    stats: WindowStats,
    *,
    date_str: str,
    threshold: float,
    core_cap_on: bool,
    summary: Optional[str],
    tip: Tuple[str, Dict[str, str]],
    lang: Optional[str],
    tz: str,
) -> List[str]:
    """The quiet-day report as Telegram HTML chunks (normally one)."""
    counts = stats.counts
    period = _period(stats, lang, tz)
    if counts.already_sent:
        header = t("quiet_header_sent", lang, date=_esc(date_str), period=period, count=str(counts.already_sent))
    else:
        header = t("quiet_header", lang, date=_esc(date_str), threshold=fmt_threshold(threshold), period=period)
    lines = [header, *_status_lines(stats, lang, tz), ""]

    if stats.searches:
        lines.append(
            t(
                "searches_line",
                lang,
                total=str(stats.searches),
                ok=str(stats.searches_ok),
                empty=str(stats.searches_empty),
                failed=str(stats.searches_failed),
            )
        )
    else:
        lines.append(t("searches_none", lang))
    lines.extend(_problem_lines(stats, lang))
    lines.append(t("new_line", lang, count=str(counts.new_jobs)))
    if counts.dropped:
        lines.append(t("dropped_line", lang, count=str(counts.dropped), detail=_drop_detail(stats, lang)))
    lines.append(t("scored_line", lang, count=str(counts.scored), detail=_scored_detail(stats, lang, core_cap_on)))
    if counts.backlog:
        lines.append(t("backlog_line", lang, count=str(counts.backlog)))

    lines.append("")
    lines.extend(_miss_lines(stats, lang))
    if summary:
        lines.extend(["", t("summary_line", lang, summary=_esc(_clip(summary, SUMMARY_CHARS)))])
    tip_key, tip_values = tip
    lines.extend(["", t("tip_line", lang, tip=t(tip_key, lang, **tip_values))])
    return chunk_html("\n".join(lines))


def format_health_line(stats: WindowStats, *, lang: Optional[str], tz: str) -> str:
    """The health block appended under a normal morning digest (starts with a blank line)."""
    if stats.first:
        period = t("health_period_day", lang)
    else:
        period = t("health_period_since", lang, since=fmt_time(stats.since, tz))
    counts = stats.counts
    lines = [
        t(
            "health_line",
            lang,
            period=period,
            searches=str(stats.searches),
            failed=str(stats.searches_failed),
            new=str(counts.new_jobs),
            dropped=str(counts.dropped),
            scored=str(counts.scored),
        ),
        *_problem_lines(stats, lang),
        *_status_lines(stats, lang, tz),
    ]
    return "\n\n" + "\n".join(lines)
