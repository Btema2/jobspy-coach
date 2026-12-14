"""Static message tables for alerts, digests and the morning health report.

``"uk"`` holds the strings that were hard-coded before the profile had an ``output_language`` and is what an
unset language keeps using (byte-identical output for imported installs); ``"en"`` is the neutral default for
every other language without a table. Values are ``str.format`` templates over HTML; every key lists the
placeholders it must contain (``REQUIRED_PLACEHOLDERS``), checked by the tests.
"""
from typing import Dict, FrozenSet, Optional

DEFAULT_LANGUAGE = "en"
LEGACY_LANGUAGE = "uk"

_UK: Dict[str, str] = {
    "salary_from": "від {amount}",
    "salary_to": "до {amount}",
    "salary_line": "\n💰 <b>Вилка:</b> {salary}",
    "wow_summary_missing": "Опис відсутній.",
    "wow_reasoning_missing": "Високий рівень відповідності профілю.",
    "wow_languages_line": "\n🌐 <b>Мови:</b> {languages}",
    "wow_body": (
        "🚨 <b>WOW JOB ALERT | Топ-Вакансія Коучингу</b>\n"
        "⭐️ <b>Оцінка: {score} / 10</b>\n\n"
        "💼 <b>Посада:</b> {title}\n"
        "🏢 <b>Компанія:</b> {company}\n"
        "📍 <b>Локація:</b> {location}{salary_line}{languages_line}\n\n"
        "💡 <b>Про вакансію:</b>\n{summary}\n\n"
        "🎯 <b>Чому це WOW:</b>\n{reasoning}"
    ),
    "wow_button": "🚀 Apply / View Job",
    "update_notice": (
        "\n\nℹ️ <i>Доступне оновлення python-jobspy: v{latest} (встановлено: v{installed}).\n"
        "Щоб оновити: <code>pip install -U python-jobspy</code></i>"
    ),
    "digest_header": (
        "☕️ <b>Ранковий Дайджест Вакансій Коучингу | {date}</b>\n"
        "Знайдено нових актуальних позицій: <b>{count}</b>\n\n"
    ),
    "digest_footer": "\n<i>Всі позиції збережено в базі. Бажаємо продуктивного дня!</i>",
    "digest_item": (
        "{idx}. ⭐️ <b>{score}/10</b> — <b>{title}</b>\n"
        "   🏢 {company} | 📍 {location}\n"
        "   💡 {summary}\n"
        "   🔗 <a href=\"{url}\">Переглянути вакансію</a>\n\n"
    ),
    "digest_part_header": "☕️ <b>Ранковий Дайджест | Частина {part}</b>\n\n",
    "test_telegram": "👋 <b>JobSpy Coach Daemon</b> | Підключення успішне! Тестове сповіщення доставлено.",
    # The morning health report (a quiet day) and the health line under a normal digest.
    "quiet_header": "🌙 <b>Тихий день | {date}</b>\nЖодна вакансія не досягла {threshold} {period}.",
    "quiet_header_sent": (
        "🌙 <b>Нових вакансій для дайджесту немає | {date}</b>\n"
        "Вже надіслано {period}: {count} (WOW-сповіщення або дайджести)."
    ),
    "period_since": "з {since}",
    "period_day": "за останні 24 год",
    "gap_line": "⚠️ Пошук не запускався з {start} до {end} (бот не працював).",
    "stuck_line": (
        "⚠️ Жоден запуск не завершився з {start}; можливо, запуск завис. "
        "Перезапустіть бота, якщо це не минеться."
    ),
    "paused_line": "⏸ Пошук призупинено; надішліть /resume, щоб відновити.",
    "searches_line": (
        "🔎 <b>Пошуки:</b> {total} ({ok} з результатами, {empty} порожніх, {failed} з помилкою)"
    ),
    "searches_none": "🔎 <b>Пошуки:</b> жодного не було",
    "problem_line": "   ⚠️ {board}: {reason} ×{count}",
    "new_line": "🆕 <b>Нові вакансії:</b> {count}",
    "dropped_line": "🚫 <b>Відсіяно до оцінювання:</b> {count}{detail}",
    "drop_short": "короткий опис",
    "drop_empty_title": "порожня назва",
    "scored_line": "🤖 <b>Оцінено ШІ:</b> {count}{detail}",
    "scored_hard": "жорсткі відмови: {count}",
    "scored_not_core": "не основна роль: {count}",
    "backlog_line": "⏳ <b>Чекають на оцінку:</b> {count}",
    "misses_header": "<b>Найближчі до порогу:</b>",
    "miss_item": (
        "{idx}. ⭐️ <b>{score}</b> — <b>{title}</b>\n"
        "   🏢 {company} | 📍 {location}\n"
        "   ➖ {reason}\n"
        "   🔗 <a href=\"{url}\">Переглянути вакансію</a>"
    ),
    "no_misses": "За цей період жодна вакансія не була оцінена.",
    "summary_line": "💬 <b>Чому більшість вакансій не пройшла:</b> {summary}",
    "tip_line": "💡 <b>Порада:</b> {tip}",
    "tip_paused": "Пошук призупинено. Надішліть /resume, коли знову захочете отримувати нові вакансії.",
    "tip_no_searches": (
        "За цей період пошук не запускався. Якщо бот не працював, перевірте, що він запускається після "
        "перезавантаження; інакше перевірте пошуки через /preview."
    ),
    "tip_all_failed": (
        "Усі пошуки завершилися з помилкою, тож нових вакансій не було. Рядки з проблемами вище показують, "
        "які сайти; більше — у /stats."
    ),
    "tip_no_new": (
        "Нових вакансій не надійшло: можливо, пошуки занадто вузькі (/roles, /markets) або сайти повертають "
        "лише вже бачені вакансії."
    ),
    "tip_rules": (
        "Більшість нових вакансій відсіяли правила для назв ще до оцінювання. Перевірте, чи правила не надто "
        "суворі: /exclusions, а відсіяні назви — у /dropped."
    ),
    "tip_unscored": "Нові вакансії надійшли, але жодну ще не оцінено; можливо, ШІ недоступний.",
    "tip_core": (
        "Більшість оцінених вакансій не визнано основною роллю. Якщо серед них є хороші, розширте визначення "
        "основної ролі (/setup або повідомлення боту)."
    ),
    "tip_dealbreakers": (
        "Більшість оцінених вакансій натрапила на неприйнятну умову. Якщо це здається надто суворим, "
        "перегляньте неприйнятні умови (/profile)."
    ),
    "tip_close": (
        "Найкращі вакансії були близько до {threshold}. Якщо вони вам підходять, поріг можна знизити "
        "через /threshold."
    ),
    "tip_scores": (
        "Більшість вакансій просто не відповідала профілю. Якщо це виглядає неправильно, перегляньте ролі "
        "(/roles) і профіль (/profile)."
    ),
    "health_line": (
        "📊 <b>{period}:</b> пошуків {searches} (з помилкою {failed}) · нових {new} · "
        "відсіяно до оцінювання {dropped} · оцінено {scored}"
    ),
    "health_period_since": "З {since}",
    "health_period_day": "Останні 24 год",
}

_EN: Dict[str, str] = {
    "salary_from": "from {amount}",
    "salary_to": "up to {amount}",
    "salary_line": "\n💰 <b>Salary:</b> {salary}",
    "wow_summary_missing": "No description available.",
    "wow_reasoning_missing": "Strong match with the profile.",
    "wow_languages_line": "\n🌐 <b>Languages:</b> {languages}",
    "wow_body": (
        "🚨 <b>WOW JOB ALERT | Top Match</b>\n"
        "⭐️ <b>Score: {score} / 10</b>\n\n"
        "💼 <b>Title:</b> {title}\n"
        "🏢 <b>Company:</b> {company}\n"
        "📍 <b>Location:</b> {location}{salary_line}{languages_line}\n\n"
        "💡 <b>About the job:</b>\n{summary}\n\n"
        "🎯 <b>Why it is a WOW:</b>\n{reasoning}"
    ),
    "wow_button": "🚀 Apply / View Job",
    "update_notice": (
        "\n\nℹ️ <i>python-jobspy update available: v{latest} (installed: v{installed}).\n"
        "To update: <code>pip install -U python-jobspy</code></i>"
    ),
    "digest_header": (
        "☕️ <b>Morning Job Digest | {date}</b>\n"
        "New relevant positions found: <b>{count}</b>\n\n"
    ),
    "digest_footer": "\n<i>All positions are saved in the database. Have a productive day!</i>",
    "digest_item": (
        "{idx}. ⭐️ <b>{score}/10</b> — <b>{title}</b>\n"
        "   🏢 {company} | 📍 {location}\n"
        "   💡 {summary}\n"
        "   🔗 <a href=\"{url}\">View job</a>\n\n"
    ),
    "digest_part_header": "☕️ <b>Morning Digest | Part {part}</b>\n\n",
    "test_telegram": "👋 <b>JobSpy Coach Daemon</b> | Connection successful! Test notification delivered.",
    # The morning health report (a quiet day) and the health line under a normal digest.
    "quiet_header": "🌙 <b>Quiet day | {date}</b>\nNothing reached {threshold} {period}.",
    "quiet_header_sent": (
        "🌙 <b>No new jobs for the digest | {date}</b>\n"
        "Already sent {period}: {count} (WOW alerts or digests)."
    ),
    "period_since": "since {since}",
    "period_day": "in the last 24 h",
    "gap_line": "⚠️ No searches ran from {start} to {end} (the bot was not running).",
    "stuck_line": "⚠️ No run has finished since {start}; a run may be stuck. Restart the bot if this stays.",
    "paused_line": "⏸ Searching is paused; send /resume to start it again.",
    "searches_line": "🔎 <b>Searches:</b> {total} ({ok} with results, {empty} empty, {failed} failed)",
    "searches_none": "🔎 <b>Searches:</b> none ran",
    "problem_line": "   ⚠️ {board}: {reason} ×{count}",
    "new_line": "🆕 <b>New jobs:</b> {count}",
    "dropped_line": "🚫 <b>Dropped before scoring:</b> {count}{detail}",
    "drop_short": "short description",
    "drop_empty_title": "empty title",
    "scored_line": "🤖 <b>Scored by AI:</b> {count}{detail}",
    "scored_hard": "hard rejects: {count}",
    "scored_not_core": "not a core role: {count}",
    "backlog_line": "⏳ <b>Waiting to be scored:</b> {count}",
    "misses_header": "<b>Closest misses:</b>",
    "miss_item": (
        "{idx}. ⭐️ <b>{score}</b> — <b>{title}</b>\n"
        "   🏢 {company} | 📍 {location}\n"
        "   ➖ {reason}\n"
        "   🔗 <a href=\"{url}\">View job</a>"
    ),
    "no_misses": "No job was scored in this period.",
    "summary_line": "💬 <b>Why most jobs missed:</b> {summary}",
    "tip_line": "💡 <b>Tip:</b> {tip}",
    "tip_paused": "Searching is paused. Send /resume when you want new jobs again.",
    "tip_no_searches": (
        "No searches ran in this period. If the bot was not running, make sure it starts again after a "
        "restart; otherwise check the searches with /preview."
    ),
    "tip_all_failed": (
        "Every search failed, so no jobs came in. The problem lines above name the boards; /stats shows more."
    ),
    "tip_no_new": (
        "No new jobs came in: the searches may be too narrow (/roles, /markets), or the boards only return "
        "jobs seen before."
    ),
    "tip_rules": (
        "Most new jobs were dropped by the title rules before scoring. Check that the rules are not too "
        "strict: /exclusions, and /dropped for the dropped titles."
    ),
    "tip_unscored": "New jobs came in, but none has been scored yet; the AI may be unavailable.",
    "tip_core": (
        "Most scored jobs were not judged a core role. If good jobs are among them, widen the core-role "
        "definition (/setup or a message to the bot)."
    ),
    "tip_dealbreakers": (
        "Most scored jobs hit a dealbreaker. If that seems too strict, review the dealbreakers (/profile)."
    ),
    "tip_close": "The best misses came close to {threshold}. If they look right to you, /threshold can lower it.",
    "tip_scores": (
        "Most jobs simply did not fit the profile. If that looks wrong, review the roles (/roles) and the "
        "profile (/profile)."
    ),
    "health_line": (
        "📊 <b>{period}:</b> {searches} searches ({failed} failed) · {new} new · "
        "{dropped} dropped before scoring · {scored} scored"
    ),
    "health_period_since": "Since {since}",
    "health_period_day": "Last 24 h",
}

TABLES: Dict[str, Dict[str, str]] = {"en": _EN, "uk": _UK}

REQUIRED_PLACEHOLDERS: Dict[str, FrozenSet[str]] = {
    "salary_from": frozenset({"amount"}),
    "salary_to": frozenset({"amount"}),
    "salary_line": frozenset({"salary"}),
    "wow_summary_missing": frozenset(),
    "wow_reasoning_missing": frozenset(),
    "wow_languages_line": frozenset({"languages"}),
    "wow_body": frozenset(
        {"score", "title", "company", "location", "salary_line", "languages_line", "summary", "reasoning"}
    ),
    "wow_button": frozenset(),
    "update_notice": frozenset({"latest", "installed"}),
    "digest_header": frozenset({"date", "count"}),
    "digest_footer": frozenset(),
    "digest_item": frozenset({"idx", "score", "title", "company", "location", "summary", "url"}),
    "digest_part_header": frozenset({"part"}),
    "test_telegram": frozenset(),
    "quiet_header": frozenset({"date", "threshold", "period"}),
    "quiet_header_sent": frozenset({"date", "period", "count"}),
    "period_since": frozenset({"since"}),
    "period_day": frozenset(),
    "gap_line": frozenset({"start", "end"}),
    "stuck_line": frozenset({"start"}),
    "paused_line": frozenset(),
    "searches_line": frozenset({"total", "ok", "empty", "failed"}),
    "searches_none": frozenset(),
    "problem_line": frozenset({"board", "reason", "count"}),
    "new_line": frozenset({"count"}),
    "dropped_line": frozenset({"count", "detail"}),
    "drop_short": frozenset(),
    "drop_empty_title": frozenset(),
    "scored_line": frozenset({"count", "detail"}),
    "scored_hard": frozenset({"count"}),
    "scored_not_core": frozenset({"count"}),
    "backlog_line": frozenset({"count"}),
    "misses_header": frozenset(),
    "miss_item": frozenset({"idx", "score", "title", "company", "location", "reason", "url"}),
    "no_misses": frozenset(),
    "summary_line": frozenset({"summary"}),
    "tip_line": frozenset({"tip"}),
    "tip_paused": frozenset(),
    "tip_no_searches": frozenset(),
    "tip_all_failed": frozenset(),
    "tip_no_new": frozenset(),
    "tip_rules": frozenset(),
    "tip_unscored": frozenset(),
    "tip_core": frozenset(),
    "tip_dealbreakers": frozenset(),
    "tip_close": frozenset({"threshold"}),
    "tip_scores": frozenset(),
    "health_line": frozenset({"period", "searches", "failed", "new", "dropped", "scored"}),
    "health_period_since": frozenset({"since"}),
    "health_period_day": frozenset(),
}


def table_language(output_language: Optional[str]) -> str:
    """The table used for a profile language: unset keeps the legacy strings, unknown codes fall back to English."""
    if output_language is None:
        return LEGACY_LANGUAGE
    return output_language if output_language in TABLES else DEFAULT_LANGUAGE


def t(key: str, output_language: Optional[str], **values: str) -> str:
    return TABLES[table_language(output_language)][key].format(**values)
