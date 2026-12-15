import html
import json
import logging
import re
from pathlib import Path
from unittest.mock import MagicMock
import httpx
import pytest

from src.notifier.telegram_notifier import TelegramNotifier
from src.notifier.templates import (
    format_digest_chunks,
    format_version_update_notice,
    format_wow_alert,
)
from src.scraper.version_checker import VersionCheckResult
from src.storage.models import JobPosting


def test_format_wow_alert_escapes_html_and_builds_markup():
    job = JobPosting(
        dedup_hash="hash1",
        site="linkedin",
        job_url="https://linkedin.com/jobs/view/123?ref=test&src=jobspy",
        title="Executive Coach <Global & Poland>",
        company="Talent & Leadership Sp. z o.o.",
        location="Lisbon & Remote",
        description="Job desc",
        eval_score=9.5,
        eval_is_wow=True,
        eval_summary_uk="Чудова роль для роботи з топами компанії.",
        eval_reasoning="Top match",
        eval_languages=["English", "Polish"],
        eval_pros=["Great salary"],
        eval_cons=[],
    )
    html_text, markup = format_wow_alert(job)
    assert "&lt;Global &amp; Poland&gt;" in html_text
    assert "Talent &amp; Leadership" in html_text
    assert "9.5 / 10" in html_text
    assert "Чудова роль для роботи з топами компанії." in html_text
    assert markup["inline_keyboard"][0][0]["url"] == job.job_url
    assert markup["inline_keyboard"][0][0]["text"] == "🚀 Apply / View Job"


def test_format_digest_chunks_split_long_messages():
    jobs = []
    for i in range(25):
        jobs.append(
            JobPosting(
                dedup_hash=f"hash_{i}",
                site="indeed",
                job_url=f"https://example.com/job/{i}",
                title=f"Coaching Role {i} with long title and details",
                company=f"Company {i}",
                location="Remote Poland",
                description="Long description",
                eval_score=8.0 - (i * 0.1),
                eval_summary_uk="Опис ролі та ключові обов'язки тренера або коуча команди.",
            )
        )

    chunks = format_digest_chunks(jobs, date_str="15.10.2026")
    assert len(chunks) >= 1
    for chunk in chunks:
        assert len(chunk) <= 3800
        assert "Ранковий Дайджест Вакансій Коучингу" in chunk or "Частина" in chunk


def test_format_digest_chunks_escapes_job_url_entities():
    job = JobPosting(
        dedup_hash="hash_url",
        site="linkedin",
        job_url="https://www.linkedin.com/jobs/view/123456?refId=abc&trackingId=def==&position=1",
        title="Career Coach & Mentor",
        company="Coaching Co. <PL>",
        location="Lisbon",
        description="Desc",
        eval_score=8.5,
        eval_summary_uk="Тестовий опис ролі.",
    )
    chunks = format_digest_chunks([job], date_str="16.10.2026 & Autumn")
    assert len(chunks) == 1
    chunk = chunks[0]
    expected_url = "https://www.linkedin.com/jobs/view/123456?refId=abc&amp;trackingId=def==&amp;position=1"
    assert f'<a href="{expected_url}">' in chunk
    assert "16.10.2026 &amp; Autumn" in chunk


def test_telegram_notifier_send_wow_alert_success(monkeypatch):
    mock_post = MagicMock()
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"ok": True}
    mock_response.raise_for_status.return_value = None
    mock_post.return_value = mock_response
    monkeypatch.setattr("httpx.Client.post", mock_post)

    notifier = TelegramNotifier(token="fake-token", chat_id="12345")
    job = JobPosting(
        dedup_hash="hash1",
        site="linkedin",
        job_url="https://example.com",
        title="Senior Coach",
        company="Corp",
        location="Remote",
        description="Desc",
        eval_score=9.5,
        eval_is_wow=True,
        eval_summary_uk="Чудова можливість.",
    )

    success = notifier.send_wow_alert(job)
    assert success is True
    assert mock_post.called

    call_args, call_kwargs = mock_post.call_args
    assert "https://api.telegram.org/botfake-token/sendMessage" in call_args
    payload = call_kwargs["json"]
    assert payload["chat_id"] == "12345"
    assert "Senior Coach" in payload["text"]
    assert payload["parse_mode"] == "HTML"
    assert payload["link_preview_options"] == {"is_disabled": True}
    assert "disable_web_page_preview" not in payload
    assert "reply_markup" in payload
    notifier.close()


def test_telegram_notifier_rate_limit_and_error_handling(monkeypatch):
    # 1. Missing credentials
    notifier_no_token = TelegramNotifier(token="", chat_id="12345")
    assert notifier_no_token.send_message("test") is False
    notifier_no_token.close()

    notifier_no_chat = TelegramNotifier(token="fake-token", chat_id="")
    assert notifier_no_chat.send_message("test") is False
    notifier_no_chat.close()

    # 2. Connection timeout error
    mock_post = MagicMock(side_effect=httpx.ConnectTimeout("Connection timed out"))
    monkeypatch.setattr("httpx.Client.post", mock_post)

    notifier = TelegramNotifier(token="fake-token", chat_id="12345")
    assert notifier.send_message("test timeout") is False
    notifier.close()

    # 3. HTTP 500 error (non-429)
    mock_resp_500 = MagicMock()
    mock_resp_500.status_code = 500
    req = httpx.Request("POST", "https://api.telegram.org")
    mock_resp_500.raise_for_status.side_effect = httpx.HTTPStatusError(
        "Server Error", request=req, response=mock_resp_500
    )
    mock_post = MagicMock(return_value=mock_resp_500)
    monkeypatch.setattr("httpx.Client.post", mock_post)

    notifier = TelegramNotifier(token="fake-token", chat_id="12345")
    assert notifier.send_message("test server error") is False
    notifier.close()

    # 4. send_daily_digest empty jobs returns 0
    notifier = TelegramNotifier(token="fake-token", chat_id="12345")
    assert notifier.send_daily_digest([], "15.10.2026") == 0
    notifier.close()

    # 5. send_daily_digest rate limit pacing (1 msg/sec sleep)
    mock_sleep = MagicMock()
    monkeypatch.setattr("time.sleep", mock_sleep)
    notifier = TelegramNotifier(token="fake-token", chat_id="12345")
    deliver_mock = MagicMock(return_value=[("12345", None)])
    monkeypatch.setattr(notifier, "deliver", deliver_mock)

    jobs = [
        JobPosting(
            dedup_hash=f"hash_{i}",
            site="indeed",
            job_url=f"https://example.com/job/{i}",
            title=f"Coaching Role {i} with long description to force chunking",
            company=f"Company {i}",
            location="Remote Poland",
            description="Long description",
            eval_score=8.0,
            eval_summary_uk="Опис ролі та обов'язків для дайджесту вакансій.",
        )
        for i in range(25)
    ]

    sent_count = notifier.send_daily_digest(jobs, "15.10.2026")
    assert sent_count > 1
    assert mock_sleep.call_count == sent_count
    mock_sleep.assert_called_with(1.0)
    notifier.close()


def test_telegram_notifier_429_retry_success(monkeypatch):
    mock_sleep = MagicMock()
    monkeypatch.setattr("time.sleep", mock_sleep)

    resp_429 = MagicMock()
    resp_429.status_code = 429
    resp_429.json.return_value = {"ok": False, "parameters": {"retry_after": 3}}
    resp_429.headers = {}

    resp_200 = MagicMock()
    resp_200.status_code = 200
    resp_200.json.return_value = {"ok": True}
    resp_200.raise_for_status.return_value = None

    mock_post = MagicMock(side_effect=[resp_429, resp_200])
    monkeypatch.setattr("httpx.Client.post", mock_post)

    with TelegramNotifier(token="fake-token", chat_id="12345") as notifier:
        result = notifier.send_message("test 429 retry")
        assert result is True
        assert mock_post.call_count == 2
        mock_sleep.assert_called_once_with(3.0)


def test_telegram_notifier_429_retry_exhausted(monkeypatch):
    mock_sleep = MagicMock()
    monkeypatch.setattr("time.sleep", mock_sleep)

    resp_429_invalid_header = MagicMock()
    resp_429_invalid_header.status_code = 429
    resp_429_invalid_header.json.side_effect = Exception("Malformed JSON")
    resp_429_invalid_header.headers = {"Retry-After": "not-an-integer"}

    resp_429_valid_header = MagicMock()
    resp_429_valid_header.status_code = 429
    resp_429_valid_header.json.return_value = {"ok": False}
    resp_429_valid_header.headers = {"Retry-After": "4"}

    mock_post = MagicMock(side_effect=[resp_429_invalid_header, resp_429_valid_header, resp_429_valid_header])
    monkeypatch.setattr("httpx.Client.post", mock_post)

    with TelegramNotifier(token="fake-token", chat_id="12345") as notifier:
        result = notifier.send_message("test 429 exhaust")
        assert result is False
        # Initial attempt + 2 retries = 3 calls
        assert mock_post.call_count == 3
        # First retry defaulted to 5.0, second retry used header 4.0
        assert mock_sleep.call_count == 2
        mock_sleep.assert_any_call(5.0)
        mock_sleep.assert_any_call(4.0)



def test_telegram_notifier_context_manager_and_client_lifecycle():
    # Managed client closed on exit
    with TelegramNotifier(token="fake-token", chat_id="12345") as notifier:
        assert not notifier._client.is_closed
    assert notifier._client.is_closed

    # External client not closed by TelegramNotifier
    external_client = httpx.Client()
    try:
        with TelegramNotifier(token="fake-token", chat_id="12345", client=external_client) as notifier:
            assert notifier._client is external_client
        assert not external_client.is_closed
    finally:
        external_client.close()


def test_format_wow_alert_with_salary_and_fallback_fields():
    job = JobPosting(
        dedup_hash="hash_salary",
        site="pracuj_pl",
        job_url="https://pracuj.pl/job/1",
        title="Agile Coach",
        company="FinTech Ltd",
        location="Krakow",
        description="Job desc",
        salary_min=18000.0,
        salary_max=24000.0,
        salary_currency="PLN",
        eval_score=None,
        eval_summary_uk=None,
        eval_reasoning=None,
        eval_languages=[],
    )
    html_text, markup = format_wow_alert(job)
    assert "💰 <b>Вилка:</b> 18000 - 24000 PLN" in html_text
    assert "⭐️ <b>Оцінка: 9.0 / 10</b>" in html_text
    assert "Опис відсутній." in html_text
    assert "Високий рівень відповідності профілю." in html_text
    assert "🌐 <b>Мови:</b>" not in html_text


def test_format_wow_alert_single_sided_salaries():
    # Min only
    job_min = JobPosting(
        dedup_hash="hash_min",
        site="linkedin",
        job_url="https://linkedin.com/1",
        title="Lead Coach",
        company="Co",
        location="Remote",
        description="Desc",
        salary_min=25000.0,
        salary_currency="PLN",
    )
    html_min, _ = format_wow_alert(job_min)
    assert "💰 <b>Вилка:</b> від 25000 PLN" in html_min
    assert " - " not in html_min

    # Max only
    job_max = JobPosting(
        dedup_hash="hash_max",
        site="indeed",
        job_url="https://indeed.com/2",
        title="Senior Coach",
        company="Co",
        location="Remote",
        description="Desc",
        salary_max=35000.0,
        salary_currency="PLN",
    )
    html_max, _ = format_wow_alert(job_max)
    assert "💰 <b>Вилка:</b> до 35000 PLN" in html_max
    assert " - " not in html_max


def test_format_wow_alert_defensive_length_guard():
    job_long = JobPosting(
        dedup_hash="hash_long",
        site="linkedin",
        job_url="https://linkedin.com/long",
        title="Executive Coach",
        company="Global Leadership",
        location="Remote",
        description="Desc",
        eval_score=9.5,
        eval_is_wow=True,
        eval_summary_uk="A" * 1000,
        eval_reasoning="B" * 1200,
    )
    html_text, _ = format_wow_alert(job_long)
    # The total message must stay well below 4096 chars
    assert len(html_text) <= 2500
    assert "A" * 650 not in html_text
    assert "B" * 850 not in html_text
    assert "..." in html_text


def test_format_digest_chunks_empty():
    chunks = format_digest_chunks([], date_str="16.10.2026")
    assert len(chunks) == 1
    assert "Знайдено нових актуальних позицій: <b>0</b>" in chunks[0]


def test_telegram_notifier_from_settings():
    from src.config import Settings

    custom_settings = Settings(
        TELEGRAM_BOT_TOKEN="my-bot-token",
        TELEGRAM_CHAT_ID="999888",
    )
    notifier = TelegramNotifier.from_settings(custom_settings, timeout=20.0)
    assert notifier.token == "my-bot-token"
    assert notifier.chat_id == "999888"
    assert notifier.timeout == 20.0
    notifier.close()

    # Default settings fallback
    default_notifier = TelegramNotifier.from_settings()
    assert isinstance(default_notifier, TelegramNotifier)
    default_notifier.close()


def test_format_version_update_notice():
    result = VersionCheckResult(
        has_update=True,
        installed_version="1.3.0",
        latest_version="1.4.0",
    )
    notice = format_version_update_notice(result)
    assert "ℹ️" in notice
    assert "Доступне оновлення python-jobspy: v1.4.0" in notice
    assert "(встановлено: v1.3.0)" in notice
    assert "<code>pip install -U python-jobspy</code>" in notice

    # Test HTML escaping of version strings
    unsafe_result = VersionCheckResult(
        has_update=True,
        installed_version="1.3.0<beta>",
        latest_version="1.4.0&test",
    )
    unsafe_notice = format_version_update_notice(unsafe_result)
    assert "v1.4.0&amp;test" in unsafe_notice
    assert "v1.3.0&lt;beta&gt;" in unsafe_notice
    assert "<beta>" not in unsafe_notice


def test_format_digest_chunks_with_update_notice():
    job = JobPosting(
        dedup_hash="hash_update_notice",
        site="linkedin",
        job_url="https://linkedin.com/jobs/view/999",
        title="Agile Coach",
        company="Coaching Org",
        location="Kyiv",
        description="Desc",
        eval_score=8.5,
        eval_summary_uk="Опис позиції коуча.",
    )
    notice = "\n\nℹ️ <i>Доступне оновлення python-jobspy: v1.4.0 (встановлено: v1.3.0).\nЩоб оновити: <code>pip install -U python-jobspy</code></i>"

    # 1. Single job with notice
    chunks = format_digest_chunks([job], date_str="22.10.2026", update_notice=notice)
    assert len(chunks) == 1
    assert notice in chunks[0]
    assert len(chunks[0]) <= 3800

    # 2. Empty jobs with notice
    empty_chunks = format_digest_chunks([], date_str="22.10.2026", update_notice=notice)
    assert len(empty_chunks) == 1
    assert notice in empty_chunks[0]
    assert "Знайдено нових актуальних позицій: <b>0</b>" in empty_chunks[0]
    assert len(empty_chunks[0]) <= 3800

    # 3. Multi-chunk split: notice must be appended ONLY to final chunk
    jobs = []
    for i in range(25):
        jobs.append(
            JobPosting(
                dedup_hash=f"hash_{i}",
                site="indeed",
                job_url=f"https://example.com/job/{i}",
                title=f"Coaching Role {i} with long title and details",
                company=f"Company {i}",
                location="Remote Poland",
                description="Long description",
                eval_score=8.0 - (i * 0.1),
                eval_summary_uk="Опис ролі та ключові обов'язки тренера або коуча команди.",
            )
        )
    multi_chunks = format_digest_chunks(jobs, date_str="22.10.2026", update_notice=notice)
    assert len(multi_chunks) > 1
    for chunk in multi_chunks:
        assert len(chunk) <= 3800
    assert notice in multi_chunks[-1]
    for chunk in multi_chunks[:-1]:
        assert notice not in chunk


def test_format_digest_chunks_without_update_notice():
    job = JobPosting(
        dedup_hash="hash_no_notice",
        site="linkedin",
        job_url="https://linkedin.com/jobs/view/888",
        title="Career Coach",
        company="Talent Inc",
        location="Lisbon",
        description="Desc",
        eval_score=8.0,
        eval_summary_uk="Тестовий опис ролі.",
    )
    chunks_default = format_digest_chunks([job], date_str="22.10.2026")
    chunks_none = format_digest_chunks([job], date_str="22.10.2026", update_notice=None)
    assert chunks_default == chunks_none
    assert "Доступне оновлення" not in chunks_default[0]


def test_send_daily_digest_forwards_update_notice(monkeypatch):
    mock_chunks = [("chunk1", []), ("chunk2", [])]
    mock_format = MagicMock(return_value=mock_chunks)
    monkeypatch.setattr("src.notifier.telegram_notifier.format_digest_messages", mock_format)

    mock_send = MagicMock(return_value=[("12345", None)])
    notifier = TelegramNotifier(token="fake-token", chat_id="12345")
    monkeypatch.setattr(notifier, "deliver", mock_send)
    monkeypatch.setattr("time.sleep", MagicMock())

    job = JobPosting(
        dedup_hash="hash_fwd",
        site="linkedin",
        job_url="https://linkedin.com/1",
        title="Coach",
        company="Co",
        location="Remote",
        description="Desc",
    )
    notice = "sample update notice"
    count = notifier.send_daily_digest([job], date_str="22.10.2026", update_notice=notice)

    assert count == 2
    mock_format.assert_called_once_with(
        [job], date_str="22.10.2026", update_notice=notice, lang=None, health_line=None
    )
    notifier.close()



def test_notifier_http_error_log_does_not_leak_token(caplog):
    import logging
    import httpx
    from src.notifier.telegram_notifier import TelegramNotifier

    fake_token = "123456:FAKEFAKEFAKEFAKEFAKEFAKEFAKE_abc-XYZ"
    transport = httpx.MockTransport(lambda request: httpx.Response(401, json={"ok": False}))
    notifier = TelegramNotifier(token=fake_token, chat_id="1")
    notifier._client = httpx.Client(transport=transport)
    with caplog.at_level(logging.DEBUG):
        assert notifier.send_message("hi") is False
    own = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("src.notifier"))
    assert own
    assert fake_token not in own
    assert "401" in own


def test_notifier_connect_error_logged_redacted_but_diagnosable(caplog):
    import logging
    import httpx
    from src.logging_config import RedactingFilter
    from src.notifier.telegram_notifier import TelegramNotifier

    fake_token = "123456:FAKEFAKEFAKEFAKEFAKEFAKEFAKE_abc-XYZ"

    def boom(request):
        raise httpx.ConnectError(f"[Errno -2] Name or service not known for {request.url}")

    notifier = TelegramNotifier(token=fake_token, chat_id="1")
    notifier._client = httpx.Client(transport=httpx.MockTransport(boom))
    with caplog.at_level(logging.DEBUG):
        assert notifier.send_message("hi") is False
    own = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("src.notifier"))
    assert fake_token not in own
    assert "Name or service not known" in own
    assert "bot<redacted>" in own


# --- i18n: unset output_language keeps today's strings byte-identical ----------------------------

LEGACY_FIXTURE = Path(__file__).parent / "fixtures" / "legacy_alert_strings.json"


def _legacy_jobs(count: int):
    return [
        JobPosting(
            dedup_hash=f"legacy_{i}",
            site="indeed",
            job_url=f"https://example.com/job/{i}?a=1&b=2",
            title=f"<ROLE> {i} & Partner",
            company=f"Company {i} <PL>",
            location="<MARKET>",
            description="Long description",
            eval_score=8.0 - (i % 10) * 0.1,
            eval_summary_uk="Опис ролі та ключові обов'язки. " * 3,
            eval_reasoning="Reasoning & detail",
            eval_languages=["English", "Polish"],
            salary_min=1000.0 + i,
            salary_max=2000.0 if i % 2 else None,
            salary_currency="PLN",
        )
        for i in range(count)
    ]


def legacy_alert_strings(**kwargs):
    """Every alert/digest/update string for fixed inputs; ``kwargs`` (e.g. lang=) go to each formatter."""
    notice = format_version_update_notice(VersionCheckResult(True, "1.4.0", "1.5.0"), **kwargs)
    jobs_wow = _legacy_jobs(5)
    jobs_wow[0].salary_min, jobs_wow[0].salary_max = None, None
    jobs_wow[1].salary_min, jobs_wow[1].salary_max = None, 3000.0
    jobs_wow[2].salary_min, jobs_wow[2].salary_max = 1500.0, 2500.5
    jobs_wow[3].eval_summary_uk, jobs_wow[3].eval_reasoning, jobs_wow[3].eval_languages = None, None, []
    jobs_wow[3].eval_score = None
    jobs_wow[4].salary_min, jobs_wow[4].salary_max = 1200.0, None  # the 'від {min}' variant
    wow = []
    for j in jobs_wow:
        text, markup = format_wow_alert(j, **kwargs)
        wow.append({"text": text, "markup": markup})
    return {
        "wow": wow,
        "update_notice": notice,
        "digest_1": format_digest_chunks(_legacy_jobs(1), "15.10.2026", update_notice=notice, **kwargs),
        "digest_40": format_digest_chunks(_legacy_jobs(40), "15.10.2026", update_notice=notice, **kwargs),
        "digest_empty_notice": format_digest_chunks(_legacy_jobs(3), "15.10.2026", **kwargs),
    }


@pytest.mark.parametrize("kwargs", [{}, {"lang": None}, {"lang": "uk"}])
def test_unset_language_output_identical(kwargs):
    golden = json.loads(LEGACY_FIXTURE.read_text(encoding="utf-8"))
    assert legacy_alert_strings(**kwargs) == golden


def test_english_alert_strings():
    cyrillic = re.compile("[Ѐ-ӿ]")
    job = _legacy_jobs(1)[0]
    job.eval_summary_uk, job.eval_reasoning = "Role summary.", "Strong match."
    text, markup = format_wow_alert(job, lang="en")
    assert "WOW" in text
    assert not cyrillic.search(text)
    assert not cyrillic.search(json.dumps(markup, ensure_ascii=False))
    missing = _legacy_jobs(1)[0]
    missing.eval_summary_uk, missing.eval_reasoning = None, None
    assert not cyrillic.search(format_wow_alert(missing, lang="en")[0])
    notice = format_version_update_notice(VersionCheckResult(True, "1.4.0", "1.5.0"), lang="en")
    assert not cyrillic.search(notice)
    jobs = _legacy_jobs(40)
    for j in jobs:
        j.eval_summary_uk = "Summary of the role."
    chunks = format_digest_chunks(jobs, "15.10.2026", update_notice=notice, lang="en")
    assert len(chunks) > 1
    for chunk in chunks:
        assert len(chunk) <= 3800
        assert not cyrillic.search(chunk)


def test_notifier_forwards_lang_to_wow_alert_and_digest(monkeypatch):
    notifier = TelegramNotifier(token="fake-token", chat_id="12345")
    sent = []
    monkeypatch.setattr(notifier, "deliver", lambda text, reply_markup=None, on_copy=None: sent.append(text) or [("12345", None)])
    monkeypatch.setattr("time.sleep", MagicMock())
    job = _legacy_jobs(1)[0]

    assert notifier.send_wow_alert(job, lang="en") is True
    assert notifier.send_daily_digest([job], "15.10.2026", lang="en") == 1

    assert "Score:" in sent[0] and "Оцінка" not in sent[0]
    assert "Morning Job Digest" in sent[1] and "Ранковий" not in sent[1]
    notifier.close()


def test_send_daily_digest_records_the_planned_message_count(monkeypatch):
    monkeypatch.setattr("time.sleep", MagicMock())
    notifier = TelegramNotifier(token="<TOKEN>", chat_id="1", client=MagicMock())
    assert notifier.last_digest_total == 0
    jobs = [
        JobPosting(
            dedup_hash=f"hash_{i}",
            site="indeed",
            job_url=f"https://example.com/job/{i}",
            title=f"Role {i}",
            company=f"Company {i}",
            location="Remote",
            description="Long description",
            eval_score=8.0,
            eval_summary_uk="s" * 590,
        )
        for i in range(10)
    ]
    results = iter([True, False, False, False, False, False])
    monkeypatch.setattr(notifier, "deliver", lambda text, reply_markup=None, on_copy=None: [("1", None)] if next(results) else [])
    sent = notifier.send_daily_digest(jobs, "15.10.2026")
    planned = len(format_digest_chunks(jobs, date_str="15.10.2026"))
    assert planned >= 2
    assert sent == 1  # the return value is still the delivered count
    assert notifier.last_digest_total == planned
    assert notifier.send_daily_digest([], "15.10.2026") == 0
    assert notifier.last_digest_total == 0


# --- several members: alerts and digests reach everyone ---------------------------------------------


def _recording_client(fail_chats=()):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append(payload)
        if payload["chat_id"] in fail_chats:
            return httpx.Response(500, json={"ok": False, "error_code": 500, "description": "down"})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def test_notifier_sends_to_the_owner_then_every_member():
    client, seen = _recording_client()
    notifier = TelegramNotifier(token="fake-token", chat_id="100", client=client)
    notifier.extra_chat_ids = ["200", "100", "", "300", "200"]  # duplicates, the owner and blanks are skipped

    assert notifier.send_message("<b>hi</b>", reply_markup={"inline_keyboard": []}) is True

    assert [p["chat_id"] for p in seen] == ["100", "200", "300"]
    assert all(p["text"] == "<b>hi</b>" and p["reply_markup"] == {"inline_keyboard": []} for p in seen)


def test_notifier_counts_a_message_as_sent_when_anyone_got_it(caplog):
    client, seen = _recording_client(fail_chats={"100"})
    notifier = TelegramNotifier(token="fake-token", chat_id="100", client=client)
    notifier.extra_chat_ids = ["200"]
    with caplog.at_level(logging.WARNING):
        assert notifier.send_message("x") is True
    assert "200" not in caplog.text and "100" not in caplog.text  # chat ids are not logged

    client, _ = _recording_client(fail_chats={"100", "200"})
    notifier = TelegramNotifier(token="fake-token", chat_id="100", client=client)
    notifier.extra_chat_ids = ["200"]
    assert notifier.send_message("x") is False


def test_notifier_without_extras_is_unchanged():
    client, seen = _recording_client()
    notifier = TelegramNotifier(token="fake-token", chat_id="100", client=client)
    assert notifier.extra_chat_ids == []
    assert notifier.send_message("x") is True
    assert [p["chat_id"] for p in seen] == ["100"]


def test_digest_reaches_every_member(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda seconds: None)
    client, seen = _recording_client()
    notifier = TelegramNotifier(token="fake-token", chat_id="100", client=client)
    notifier.extra_chat_ids = ["200"]
    job = JobPosting(
        dedup_hash="h", site="indeed", job_url="https://example.com/1", title="Role", company="Co",
        location="Remote", description="d", eval_score=7.0, eval_summary_uk="s",
    )

    assert notifier.send_daily_digest([job], "15.10.2026") == 1
    assert [p["chat_id"] for p in seen] == ["100", "200"]


# --- fit lines: work mode, place and language checks of jobs with stored facts ----------------------


def _fit_job(n: int = 1, **kw) -> JobPosting:
    values = dict(
        dedup_hash=f"fit_{n}", site="linkedin", job_url=f"https://example.com/fit/{n}", title=f"Role {n}",
        company="Example Co", location="Lisbon, Portugal", description="d", eval_score=8.0,
        eval_summary_uk="Summary.", eval_reasoning="Reasoning.", eval_work_mode="hybrid",
        eval_office_city="Lisbon", eval_location_verdict="ok", eval_location_reason="city_ok",
    )
    values.update(kw)
    return JobPosting(**values)


def _checks(*items):
    return [{"code": c, "need": need, "have": have, "verdict": v} for c, need, have, v in items]


def test_wow_alert_shows_the_location_and_language_lines_in_english():
    job = _fit_job(
        eval_language_verdict="gap",
        eval_language_checks=_checks(("en", "C1", "C1", "ok"), ("de", "C1", "B1", "gap")),
        eval_languages=["English", "German"],
    )
    text, _ = format_wow_alert(job, lang="en")
    expected = (
        "\n🌐 <b>Languages:</b> English, German"
        "\n📍 Hybrid · Lisbon — in your cities"
        "\n🗣 German C1 required · you B1 (gap); English C1 required · you C1 (ok)\n\n"
    )
    assert expected in text


def test_digest_item_carries_the_fit_lines_indented():
    job = _fit_job(
        eval_work_mode="remote", eval_office_city=None, location="Portugal",
        eval_location_verdict="ok", eval_location_reason="remote_ok",
        eval_language_verdict="stretch", eval_language_checks=_checks(("es", "C1", "B2", "stretch")),
    )
    chunk = format_digest_chunks([job], "15.10.2026", lang="en")[0]
    assert (
        "   🏢 Example Co | 📍 Portugal\n"
        "   📍 Remote · Portugal — remote in your countries\n"
        "   🗣 Spanish C1 required · you B2 (stretch)\n"
        "   💡 Summary.\n"
    ) in chunk


@pytest.mark.parametrize(
    "mode,city,location,verdict,reason,line",
    [
        ("onsite", "Munich", "Munich, Germany", "mismatch", "city_outside",
         "📍 On-site · Munich — outside your cities"),
        ("hybrid", None, "Germany", "unclear", "city_unknown", "📍 Hybrid · Germany — city not stated (check)"),
        ("unknown", None, "Vienna, Austria", "unclear", "unknown_city_outside",
         "📍 Work mode not stated · Vienna — outside your cities (check)"),
        ("unknown", None, "Remote", "unclear", "unknown_no_city", "📍 Work mode not stated — work mode and city unclear (check)"),
        ("remote", None, "Remote", "mismatch", "remote_not_wanted", "📍 Remote — remote, which you did not choose"),
        ("remote", None, "Austria", "mismatch", "remote_country_outside", "📍 Remote · Austria — remote outside your countries"),
        ("remote", None, "Remote", "unclear", "remote_country_unknown", "📍 Remote — remote, country unclear (check)"),
        ("onsite", "Porto", "Porto", "mismatch", "onsite_not_wanted", "📍 On-site · Porto — office work, which you did not choose"),
        ("unknown", None, "Porto", "ok", "unknown_city_ok", "📍 Work mode not stated · Porto — in your cities"),
        # the office city is read like the decision reads it: a remote word or a region is no city
        ("hybrid", "Remote", "Porto, Porto, Portugal", "ok", "city_ok", "📍 Hybrid · Porto — in your cities"),
        ("hybrid", "Europe", "Porto, Porto, Portugal", "ok", "city_ok", "📍 Hybrid · Porto — in your cities"),
    ],
)
def test_location_line_per_reason(mode, city, location, verdict, reason, line):
    job = _fit_job(
        eval_work_mode=mode, eval_office_city=city, location=location,
        eval_location_verdict=verdict, eval_location_reason=reason,
    )
    text, _ = format_wow_alert(job, lang="en")
    assert "\n" + line + "\n\n" in text


def test_language_line_lists_at_most_three_worst_first_and_names_unknown_codes():
    job = _fit_job(
        eval_location_verdict=None, eval_location_reason=None, eval_language_verdict="gap",
        eval_language_checks=_checks(
            ("en", "B2", "C1", "ok"), ("fr", "B2", "B1", "stretch"), ("xx", None, None, "gap"),
            ("de", "C1", "A2", "gap"), ("es", None, "native", "ok"),
        ),
    )
    text, _ = format_wow_alert(job, lang="en")
    line = [ln for ln in text.split("\n") if ln.startswith("🗣 ")]
    assert line == [
        "🗣 XX required, level not stated · you — (gap); German C1 required · you A2 (gap); "
        "French B2 required · you B1 (stretch)"
    ]
    assert "📍 Hybrid" not in text  # no location verdict: no location line


def test_fit_lines_in_ukrainian():
    job = _fit_job(
        eval_language_verdict="stretch",
        eval_language_checks=_checks(("de", "B2", "B1", "stretch"), ("en", None, "C1", "ok")),
    )
    text, _ = format_wow_alert(job)  # unset language: the uk table
    assert "\n📍 Гібрид · Lisbon — у ваших містах" in text
    assert "\n🗣 Німецька: потрібно B2 · у вас B1 (на межі); Англійська: потрібна, рівень не вказано · у вас C1 (підходить)" in text
    chunk = format_digest_chunks([job], "15.10.2026", lang="uk")[0]
    assert "\n   📍 Гібрид · Lisbon — у ваших містах\n   🗣 Німецька" in chunk


def test_fit_lines_escape_the_office_city_and_codes():
    job = _fit_job(
        eval_office_city="Lisbon <HQ> & Co", eval_language_verdict="gap",
        eval_language_checks=_checks(("<b", "C1&", None, "gap")),
    )
    text, _ = format_wow_alert(job, lang="en")
    assert "📍 Hybrid · Lisbon &lt;HQ&gt; &amp; Co — in your cities" in text
    assert "<HQ>" not in text and "<B" not in text
    assert "&lt;B C1&amp; required" in text
    chunk = format_digest_chunks([job], "15.10.2026", lang="en")[0]
    assert "Lisbon &lt;HQ&gt; &amp; Co" in chunk and "<HQ>" not in chunk


def test_no_facts_means_no_fit_lines_even_with_verdicts():
    plain = _fit_job(eval_work_mode=None)
    with_facts = _fit_job()
    for lang in ("en", "uk"):
        text, _ = format_wow_alert(plain, lang=lang)
        assert "📍 Hybrid" not in text and "📍 Гібрид" not in text and "🗣" not in text
        bare = JobPosting(**{**plain.__dict__, "eval_location_verdict": None, "eval_location_reason": None})
        assert format_wow_alert(bare, lang=lang) == format_wow_alert(plain, lang=lang)
        assert format_digest_chunks([bare], "1.1", lang=lang) == format_digest_chunks([plain], "1.1", lang=lang)
        assert format_wow_alert(with_facts, lang=lang)[0] != text
    no_checks = _fit_job(eval_location_verdict=None, eval_language_verdict="ok", eval_language_checks=[])
    assert "🗣" not in format_wow_alert(no_checks, lang="en")[0]
    assert "📍 Hybrid" not in format_wow_alert(no_checks, lang="en")[0]


def test_an_answer_without_facts_shows_its_location_line():
    """No stored facts, but the location could not be decided because the answer reported no work mode."""
    job = _fit_job(eval_work_mode=None, eval_office_city=None, location="Munich, Bavaria, Germany",
                   eval_location_verdict="unclear", eval_location_reason="facts_missing")
    text, _ = format_wow_alert(job, lang="en")
    assert "\n📍 Work mode not stated · Munich — work mode not reported (check)\n\n" in text
    assert "🗣" not in text
    chunk = format_digest_chunks([job], "15.10.2026", lang="uk")[0]
    assert "\n   📍 Формат роботи не вказано · Munich — формат роботи не визначено (перевірте)\n" in chunk


@pytest.mark.parametrize(
    "fields, place",
    [
        # unknown work mode: the decision read only the job's own city
        (dict(eval_work_mode="unknown", eval_office_city="Hamburg", location="Berlin, Germany",
              eval_location_verdict="ok", eval_location_reason="unknown_city_ok"), "Berlin"),
        (dict(eval_work_mode="unknown", eval_office_city="Berlin", location="Hamburg, Germany",
              eval_location_verdict="unclear", eval_location_reason="unknown_city_outside"), "Hamburg"),
        # remote: the country the remote decision read
        (dict(eval_work_mode="remote", eval_office_city="Lisbon", location="Remote, Germany",
              eval_location_verdict="mismatch", eval_location_reason="remote_country_outside"), "Germany"),
        # hybrid: the office city
        (dict(eval_work_mode="hybrid", eval_office_city="Porto", location="Lisbon, Portugal",
              eval_location_verdict="ok", eval_location_reason="city_ok"), "Porto"),
    ],
)
def test_fit_line_shows_the_place_the_decision_read(fields, place):
    job = _fit_job(**fields)
    text, _ = format_wow_alert(job, lang="en")
    line = next(line for line in text.split("\n") if line.startswith("📍") and " — " in line)
    assert f" · {place} — " in line
    chunk = format_digest_chunks([job], "15.10.2026", lang="en")[0]
    assert f" · {place} — " in chunk


def test_an_answer_without_facts_under_languages_only_shows_no_fit_line():
    """Only languages set: the reason marks the missing facts, but there is no location verdict to show."""
    job = _fit_job(eval_work_mode=None, eval_office_city=None, eval_location_verdict=None,
                   eval_location_reason="facts_missing")
    bare = _fit_job(eval_work_mode=None, eval_office_city=None, eval_location_verdict=None,
                    eval_location_reason=None)
    for lang in ("en", "uk"):
        assert format_wow_alert(job, lang=lang) == format_wow_alert(bare, lang=lang)
        assert format_digest_chunks([job], "1.1", lang=lang) == format_digest_chunks([bare], "1.1", lang=lang)
        assert format_wow_alert(job, lang=lang)[0].count("📍") == 1  # the location line of the template only


def test_digest_with_fit_lines_still_chunks_within_the_limit():
    jobs = [
        _fit_job(
            n, title="Long role title " * 8, company="Company " * 6, eval_office_city="Lisbon " * 10,
            eval_summary_uk="Summary sentence. " * 30, eval_language_verdict="gap",
            eval_language_checks=_checks(("de", "C1", "B1", "gap"), ("fr", "B2", "B1", "stretch"),
                                         ("en", "C1", "C1", "ok")),
        )
        for n in range(40)
    ]
    for lang in ("en", "uk"):
        chunks = format_digest_chunks(jobs, "15.10.2026", lang=lang)
        assert len(chunks) > 1
        assert all(len(chunk) <= 3800 for chunk in chunks)
        assert sum(chunk.count("\n   🗣 ") for chunk in chunks) == 40
