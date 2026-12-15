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
        "📍 <b>Локація:</b> {location}{salary_line}{languages_line}{fit_lines}\n\n"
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
        "   🏢 {company} | 📍 {location}{fit_lines}\n"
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
    # Fit lines under an alert or digest item (only for jobs with stored facts; see ``templates``).
    "fit_location_line": "📍 {mode}{place} — {verdict}",
    "work_mode_remote": "Віддалено",
    "work_mode_hybrid": "Гібрид",
    "work_mode_onsite": "В офісі",
    "work_mode_unknown": "Формат роботи не вказано",
    "fit_reason_remote_ok": "віддалено у ваших країнах",
    "fit_reason_remote_not_wanted": "віддалено, а ви цього не обирали",
    "fit_reason_remote_country_outside": "віддалено поза вашими країнами",
    "fit_reason_remote_country_unknown": "віддалено, країна неясна (перевірте)",
    "fit_reason_onsite_not_wanted": "робота в офісі, а ви цього не обирали",
    "fit_reason_city_ok": "у ваших містах",
    "fit_reason_city_outside": "поза вашими містами",
    "fit_reason_city_unknown": "місто не вказано (перевірте)",
    "fit_reason_unknown_city_ok": "у ваших містах",
    "fit_reason_unknown_city_outside": "поза вашими містами (перевірте)",
    "fit_reason_unknown_no_city": "формат роботи й місто неясні (перевірте)",
    "fit_reason_facts_missing": "формат роботи не визначено (перевірте)",
    "fit_language_line": "🗣 {items}",
    "fit_language_item": "{name}: потрібно {need} · у вас {have} ({verdict})",
    "fit_language_item_no_level": "{name}: потрібна, рівень не вказано · у вас {have} ({verdict})",
    "fit_verdict_ok": "підходить",
    "fit_verdict_stretch": "на межі",
    "fit_verdict_gap": "не вистачає",
    "fit_have_none": "—",
    # Feedback buttons on WOW alerts and digest items (labels only; the bot's own replies are English).
    "fb_up": "👍",
    "fb_down": "👎",
    "fb_item": "#{n} {label}",
    "fb_chosen": "{label} ✓",
    "fb_chosen_reason": "{label} · {reason} ✓",
    "fb_reason_wrong_role": "Не та роль",
    "fb_reason_location": "Локація",
    "fb_reason_language": "Мова",
    "fb_reason_seniority": "Рівень посади",
    "fb_reason_requirements": "Завеликі вимоги",
    "fb_reason_other": "Інше (відповідайте, чому)",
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
        "📍 <b>Location:</b> {location}{salary_line}{languages_line}{fit_lines}\n\n"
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
        "   🏢 {company} | 📍 {location}{fit_lines}\n"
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
    # Fit lines under an alert or digest item (only for jobs with stored facts; see ``templates``).
    "fit_location_line": "📍 {mode}{place} — {verdict}",
    "work_mode_remote": "Remote",
    "work_mode_hybrid": "Hybrid",
    "work_mode_onsite": "On-site",
    "work_mode_unknown": "Work mode not stated",
    "fit_reason_remote_ok": "remote in your countries",
    "fit_reason_remote_not_wanted": "remote, which you did not choose",
    "fit_reason_remote_country_outside": "remote outside your countries",
    "fit_reason_remote_country_unknown": "remote, country unclear (check)",
    "fit_reason_onsite_not_wanted": "office work, which you did not choose",
    "fit_reason_city_ok": "in your cities",
    "fit_reason_city_outside": "outside your cities",
    "fit_reason_city_unknown": "city not stated (check)",
    "fit_reason_unknown_city_ok": "in your cities",
    "fit_reason_unknown_city_outside": "outside your cities (check)",
    "fit_reason_unknown_no_city": "work mode and city unclear (check)",
    "fit_reason_facts_missing": "work mode not reported (check)",
    "fit_language_line": "🗣 {items}",
    "fit_language_item": "{name} {need} required · you {have} ({verdict})",
    "fit_language_item_no_level": "{name} required, level not stated · you {have} ({verdict})",
    "fit_verdict_ok": "ok",
    "fit_verdict_stretch": "stretch",
    "fit_verdict_gap": "gap",
    "fit_have_none": "—",
    # Feedback buttons on WOW alerts and digest items (labels only; the bot's own replies are English).
    "fb_up": "👍",
    "fb_down": "👎",
    "fb_item": "#{n} {label}",
    "fb_chosen": "{label} ✓",
    "fb_chosen_reason": "{label} · {reason} ✓",
    "fb_reason_wrong_role": "Wrong role",
    "fb_reason_location": "Location",
    "fb_reason_language": "Language",
    "fb_reason_seniority": "Seniority",
    "fb_reason_requirements": "Requirements too far",
    "fb_reason_other": "Other (reply with why)",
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
        {"score", "title", "company", "location", "salary_line", "languages_line", "fit_lines", "summary",
         "reasoning"}
    ),
    "wow_button": frozenset(),
    "update_notice": frozenset({"latest", "installed"}),
    "digest_header": frozenset({"date", "count"}),
    "digest_footer": frozenset(),
    "digest_item": frozenset({"idx", "score", "title", "company", "location", "fit_lines", "summary", "url"}),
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
    "fit_location_line": frozenset({"mode", "place", "verdict"}),
    "work_mode_remote": frozenset(),
    "work_mode_hybrid": frozenset(),
    "work_mode_onsite": frozenset(),
    "work_mode_unknown": frozenset(),
    "fit_reason_remote_ok": frozenset(),
    "fit_reason_remote_not_wanted": frozenset(),
    "fit_reason_remote_country_outside": frozenset(),
    "fit_reason_remote_country_unknown": frozenset(),
    "fit_reason_onsite_not_wanted": frozenset(),
    "fit_reason_city_ok": frozenset(),
    "fit_reason_city_outside": frozenset(),
    "fit_reason_city_unknown": frozenset(),
    "fit_reason_unknown_city_ok": frozenset(),
    "fit_reason_unknown_city_outside": frozenset(),
    "fit_reason_unknown_no_city": frozenset(),
    "fit_reason_facts_missing": frozenset(),
    "fit_language_line": frozenset({"items"}),
    "fit_language_item": frozenset({"name", "need", "have", "verdict"}),
    "fit_language_item_no_level": frozenset({"name", "have", "verdict"}),
    "fit_verdict_ok": frozenset(),
    "fit_verdict_stretch": frozenset(),
    "fit_verdict_gap": frozenset(),
    "fit_have_none": frozenset(),
    "fb_up": frozenset(),
    "fb_down": frozenset(),
    "fb_item": frozenset({"n", "label"}),
    "fb_chosen": frozenset({"label"}),
    "fb_chosen_reason": frozenset({"label", "reason"}),
    "fb_reason_wrong_role": frozenset(),
    "fb_reason_location": frozenset(),
    "fb_reason_language": frozenset(),
    "fb_reason_seniority": frozenset(),
    "fb_reason_requirements": frozenset(),
    "fb_reason_other": frozenset(),
}

# Ukrainian names of the languages in ``src.evaluator.rubric.LANGUAGE_NAMES`` (same codes; a test keeps them in
# step), for the language fit line of the ``uk`` table.
UK_LANGUAGE_NAMES: Dict[str, str] = {
    "en": "Англійська", "uk": "Українська", "pl": "Польська", "de": "Німецька", "fr": "Французька",
    "es": "Іспанська", "it": "Італійська", "pt": "Португальська", "nl": "Нідерландська", "cs": "Чеська",
    "sk": "Словацька", "ro": "Румунська", "bg": "Болгарська", "hu": "Угорська", "sv": "Шведська",
    "da": "Данська", "no": "Норвезька", "fi": "Фінська", "tr": "Турецька", "ru": "Російська", "el": "Грецька",
    "lt": "Литовська", "lv": "Латиська", "et": "Естонська", "hr": "Хорватська", "sr": "Сербська",
    "sl": "Словенська",
}


def table_language(output_language: Optional[str]) -> str:
    """The table used for a profile language: unset keeps the legacy strings, unknown codes fall back to English."""
    if output_language is None:
        return LEGACY_LANGUAGE
    return output_language if output_language in TABLES else DEFAULT_LANGUAGE


def t(key: str, output_language: Optional[str], **values: str) -> str:
    return TABLES[table_language(output_language)][key].format(**values)


def language_name(code: str, output_language: Optional[str]) -> str:
    """The name of a language code in the table language (English names from the rubric's table); an unknown
    code is shown upper-cased. Not escaped."""
    if table_language(output_language) == "uk":
        names = UK_LANGUAGE_NAMES
    else:
        # Imported here: the evaluator package is heavy, and the tables must stay importable on their own.
        from src.evaluator.rubric import LANGUAGE_NAMES as names
    return names.get(code, code.upper())
