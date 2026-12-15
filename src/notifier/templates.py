import html
from typing import Any, Dict, List, Optional, Sequence, Tuple
from src.evaluator.schemas import WORK_MODES
from src.evaluator.scoring import LOCATION_REASONS, REASON_FACTS_MISSING, fit_place
from src.i18n import language_name, t
from src.scraper.version_checker import VersionCheckResult
from src.storage.models import JobPosting

MAX_FIT_LANGUAGES = 3
_VERDICT_ORDER = {"gap": 0, "stretch": 1, "ok": 2}  # worst first
WOW_LINE_PREFIX = "\n"
DIGEST_LINE_PREFIX = "\n   "


def _format_salary_val(val: Optional[float]) -> Optional[str]:
    if val is None:
        return None
    try:
        f = float(val)
        if f.is_integer():
            return str(int(f))
        return f"{f:g}"
    except (ValueError, TypeError):
        return str(val)


def _format_salary_line(job: JobPosting, lang: Optional[str] = None) -> str:
    min_val = job.salary_min if (job.salary_min is not None and job.salary_min > 0) else None
    max_val = job.salary_max if (job.salary_max is not None and job.salary_max > 0) else None

    if min_val is None and max_val is None:
        return ""

    min_str = _format_salary_val(min_val)
    max_str = _format_salary_val(max_val)

    curr = f" {html.escape(job.salary_currency.strip())}" if job.salary_currency and job.salary_currency.strip() else ""

    if min_str is not None and max_str is not None:
        sal = f"{min_str} - {max_str}{curr}"
    elif min_str is not None:
        sal = t("salary_from", lang, amount=f"{min_str}{curr}")
    elif max_str is not None:
        sal = t("salary_to", lang, amount=f"{max_str}{curr}")
    else:
        return ""

    return t("salary_line", lang, salary=sal)


def _truncate_escaped_html(text: str, max_length: int) -> str:
    if len(text) <= max_length:
        return text
    cutoff = max_length - 3
    truncated = text[:cutoff]
    last_amp = truncated.rfind("&")
    last_semi = truncated.rfind(";")
    if last_amp != -1 and last_amp > last_semi:
        truncated = truncated[:last_amp]
    return truncated.rstrip() + "..."


def _location_fit_line(job: JobPosting, lang: Optional[str]) -> Optional[str]:
    reason = job.eval_location_reason
    if not job.eval_location_verdict or reason not in LOCATION_REASONS:
        return None
    mode = job.eval_work_mode if job.eval_work_mode in WORK_MODES else "unknown"
    place = fit_place(job)  # the place the decision read
    return t(
        "fit_location_line",
        lang,
        mode=t(f"work_mode_{mode}", lang),
        place=f" · {html.escape(place)}" if place else "",
        verdict=t(f"fit_reason_{reason}", lang),
    )


def _language_fit_item(check: Dict[str, Any], lang: Optional[str]) -> str:
    code, need, have = check.get("code"), check.get("need"), check.get("have")
    values = dict(
        name=html.escape(language_name(str(code or ""), lang)),
        have=html.escape(str(have)) if have else t("fit_have_none", lang),
        verdict=t(f"fit_verdict_{check['verdict']}", lang),
    )
    if not need:
        return t("fit_language_item_no_level", lang, **values)
    return t("fit_language_item", lang, need=html.escape(str(need)), **values)


def _language_fit_line(job: JobPosting, lang: Optional[str]) -> Optional[str]:
    checks = job.eval_language_checks if isinstance(job.eval_language_checks, list) else []
    usable = [c for c in checks if isinstance(c, dict) and c.get("verdict") in _VERDICT_ORDER]
    if not job.eval_language_verdict or not usable:
        return None
    worst_first = sorted(usable, key=lambda c: _VERDICT_ORDER[c["verdict"]])[:MAX_FIT_LANGUAGES]
    return t("fit_language_line", lang, items="; ".join(_language_fit_item(c, lang) for c in worst_first))


def format_fit_lines(job: JobPosting, lang: Optional[str] = None, prefix: str = WOW_LINE_PREFIX) -> str:
    """Where the job is and how its required languages compare, each line starting with ``prefix``.

    Empty unless the job has stored facts (``eval_work_mode`` set) or its fact-mode answer reported none
    (location reason ``facts_missing``, a location line only): every other job keeps today's text. The
    location line needs a location verdict, the language line a language verdict and at least one check (at
    most ``MAX_FIT_LANGUAGES``, worst first). Every value from the job or the model is escaped.
    """
    if job.eval_work_mode is None:
        if job.eval_location_reason == REASON_FACTS_MISSING:
            line = _location_fit_line(job, lang)
            return prefix + line if line else ""
        return ""
    lines = [line for line in (_location_fit_line(job, lang), _language_fit_line(job, lang)) if line]
    return "".join(prefix + line for line in lines)


def format_wow_alert(job: JobPosting, lang: Optional[str] = None) -> Tuple[str, Dict[str, Any]]:
    title_esc = html.escape(job.title or "")
    comp_esc = html.escape(job.company or "")
    loc_esc = html.escape(job.location or "")

    summary_raw = job.eval_summary_uk or t("wow_summary_missing", lang)
    summary_esc = html.escape(summary_raw)
    if len(summary_esc) > 600:
        summary_esc = _truncate_escaped_html(summary_esc, 600)

    reasoning_raw = job.eval_reasoning or t("wow_reasoning_missing", lang)
    reasoning_esc = html.escape(reasoning_raw)
    if len(reasoning_esc) > 800:
        reasoning_esc = _truncate_escaped_html(reasoning_esc, 800)

    score_str = f"{job.eval_score:.1f}" if job.eval_score is not None else "9.0"

    salary_line = _format_salary_line(job, lang)

    langs_line = ""
    if job.eval_languages:
        langs_esc = html.escape(", ".join(job.eval_languages))
        langs_line = t("wow_languages_line", lang, languages=langs_esc)

    msg = t(
        "wow_body",
        lang,
        score=score_str,
        title=title_esc,
        company=comp_esc,
        location=loc_esc,
        salary_line=salary_line,
        languages_line=langs_line,
        fit_lines=format_fit_lines(job, lang, WOW_LINE_PREFIX),
        summary=summary_esc,
        reasoning=reasoning_esc,
    )

    return msg, wow_markup(job, lang)


# --- feedback buttons ------------------------------------------------------------------------------------

FEEDBACK_PREFIX = "fb:"  # fb:<job_id>:up|down
REASON_PREFIX = "fr:"  # fr:<job_id>:<reason code>
FEEDBACK_REASONS = ("wrong_role", "location", "language", "seniority", "requirements", "other")
# (verdict, reason code or None) of one member for one job
FeedbackState = Tuple[str, Optional[str]]


def _item_label(label: str, item_no: Optional[int], lang: Optional[str]) -> str:
    return t("fb_item", lang, n=str(item_no), label=label) if item_no is not None else label


def verdict_row(
    job_id: int, lang: Optional[str], item_no: Optional[int] = None, state: Optional[FeedbackState] = None
) -> List[Dict[str, Any]]:
    """``👍`` / ``👎`` for one job (``#N`` in front on a digest); the chosen one carries ``✓`` (and its reason)."""
    up, down = t("fb_up", lang), t("fb_down", lang)
    if state is not None and state[0] == "up":
        up = t("fb_chosen", lang, label=up)
    elif state is not None and state[0] == "down":
        reason = state[1]
        if reason in FEEDBACK_REASONS:
            down = t("fb_chosen_reason", lang, label=down, reason=t(f"fb_reason_{reason}", lang))
        else:
            down = t("fb_chosen", lang, label=down)
    return [
        {"text": _item_label(up, item_no, lang), "callback_data": f"{FEEDBACK_PREFIX}{job_id}:up"},
        {"text": _item_label(down, item_no, lang), "callback_data": f"{FEEDBACK_PREFIX}{job_id}:down"},
    ]


def reason_rows(job_id: int, lang: Optional[str], item_no: Optional[int] = None) -> List[List[Dict[str, Any]]]:
    """The one-tap reasons after a 👎, two per row."""
    buttons = [
        {"text": _item_label(t(f"fb_reason_{code}", lang), item_no, lang),
         "callback_data": f"{REASON_PREFIX}{job_id}:{code}"}
        for code in FEEDBACK_REASONS
    ]
    return [buttons[i:i + 2] for i in range(0, len(buttons), 2)]


def wow_markup(
    job: JobPosting, lang: Optional[str] = None, state: Optional[FeedbackState] = None, reasons: bool = False
) -> Dict[str, Any]:
    """The open-job button, then (for a stored job) the feedback row, or the reasons after a 👎."""
    rows: List[List[Dict[str, Any]]] = [[{"text": t("wow_button", lang), "url": job.job_url}]]
    if job.id is not None:
        rows.extend(reason_rows(job.id, lang) if reasons else [verdict_row(job.id, lang, state=state)])
    return {"inline_keyboard": rows}


def digest_markup(
    items: Sequence[Tuple[int, int]],
    lang: Optional[str] = None,
    states: Optional[Dict[int, FeedbackState]] = None,
    reasons_for: Optional[int] = None,
) -> Optional[Dict[str, Any]]:
    """One ``#N 👍`` / ``#N 👎`` row per ``(item_no, job_id)``; item ``reasons_for`` shows its reasons instead."""
    states = states or {}
    rows: List[List[Dict[str, Any]]] = []
    for item_no, job_id in items:
        if item_no == reasons_for:
            rows.extend(reason_rows(job_id, lang, item_no))
        else:
            rows.append(verdict_row(job_id, lang, item_no, states.get(job_id)))
    return {"inline_keyboard": rows} if rows else None


def format_version_update_notice(result: VersionCheckResult, lang: Optional[str] = None) -> str:
    """Formats the update notice for the Telegram HTML digest (language table per the profile)."""
    latest_esc = html.escape(result.latest_version)
    installed_esc = html.escape(result.installed_version)
    return t("update_notice", lang, latest=latest_esc, installed=installed_esc)


def format_digest_chunks(
    jobs: List[JobPosting],
    date_str: str,
    update_notice: Optional[str] = None,
    lang: Optional[str] = None,
    health_line: Optional[str] = None,
) -> List[str]:
    """The digest as HTML chunks; ``health_line`` (the morning health block) and ``update_notice`` close the last."""
    return [text for text, _ in format_digest_messages(
        jobs, date_str, update_notice=update_notice, lang=lang, health_line=health_line
    )]


def format_digest_messages(
    jobs: List[JobPosting],
    date_str: str,
    update_notice: Optional[str] = None,
    lang: Optional[str] = None,
    health_line: Optional[str] = None,
) -> List[Tuple[str, List[Tuple[int, JobPosting]]]]:
    """``format_digest_chunks`` with the ``(item number, job)`` pairs each chunk shows (for its buttons)."""
    date_esc = html.escape(date_str or "")
    header = t("digest_header", lang, date=date_esc, count=str(len(jobs)))
    standard_footer = t("digest_footer", lang)
    final_footer = standard_footer + (health_line or "") + (update_notice if update_notice else "")

    chunks: List[Tuple[str, List[Tuple[int, JobPosting]]]] = []
    current_chunk = header
    current_items: List[Tuple[int, JobPosting]] = []
    chunk_index = 1
    total_jobs = len(jobs)

    for idx, job in enumerate(jobs, start=1):
        score_str = f"{job.eval_score:.1f}" if job.eval_score is not None else "-"
        title_esc = html.escape(job.title or "")
        comp_esc = html.escape(job.company or "")
        loc_esc = html.escape(job.location or "")
        summary_esc = html.escape(job.eval_summary_uk or "")
        url_esc = html.escape(job.job_url or "", quote=True)

        item_str = t(
            "digest_item",
            lang,
            idx=str(idx),
            score=score_str,
            title=title_esc,
            company=comp_esc,
            location=loc_esc,
            fit_lines=format_fit_lines(job, lang, DIGEST_LINE_PREFIX),
            summary=summary_esc,
            url=url_esc,
        )

        needed_footer = final_footer if idx == total_jobs else standard_footer
        if len(current_chunk) + len(item_str) + len(needed_footer) > 3800:
            current_chunk += standard_footer
            chunks.append((current_chunk, current_items))
            chunk_index += 1
            current_chunk = t("digest_part_header", lang, part=str(chunk_index)) + item_str
            current_items = [(idx, job)]
        else:
            current_chunk += item_str
            current_items.append((idx, job))

    current_chunk += final_footer
    chunks.append((current_chunk, current_items))
    return chunks
